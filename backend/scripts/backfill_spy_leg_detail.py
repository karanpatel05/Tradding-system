"""Add strikes and leg prices to an already published SPY daily backtest.

Re-prices every traded day with ``price_session`` and keeps the new leg columns
only when the re-priced costs equal the published ones exactly; a mismatched day
keeps blank detail and is listed. Published figures, entry gaps and row order are
never changed. Reads ``--source`` and writes ``--out``; it never touches the
runtime export, its refresh lock or the bundled snapshot.

    python -m scripts.backfill_spy_leg_detail --source in.csv --out out.csv \\
        --progress progress.json
"""

import argparse
import csv
from datetime import date
import json
from pathlib import Path
import time

import httpx

from app.broker import alpaca_client
from app.services import spy_research_report as report
from app.services.backtest_equity import COST_FIELDS
from scripts.daily_backtest import exchange_sessions
from scripts.spy_research_days import price_session


def _with_retry(fn, attempts=6):
    for attempt in range(attempts):
        try:
            return fn()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 429 or attempt == attempts - 1:
                raise
        except httpx.TransportError:
            if attempt == attempts - 1:
                raise
        time.sleep(15 * (attempt + 1))


def backfill(source: Path, out: Path, progress: Path, data_client, calendar_client, pause: float) -> dict:
    with source.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) not in report.ACCEPTED_HEADERS:
            raise ValueError("Unexpected SPY daily CSV columns")
        rows = [dict.fromkeys(report.DAILY_FIELDS, "") | row for row in reader]
    done = json.loads(progress.read_text()) if progress.exists() else {}
    traded = [r for r in rows if r["contracts"] == "1"]
    sessions = {s["date"]: s for s in exchange_sessions(
        calendar_client, date.fromisoformat(rows[0]["date"]), date.fromisoformat(rows[-1]["date"]))}
    for i, row in enumerate(traded, 1):
        day = row["date"]
        if day in done:
            continue
        amounts, reason = _with_retry(lambda: price_session(data_client, sessions[day]))
        if amounts is None:
            done[day] = {"mismatch": f"re-priced as an entry gap ({reason})"}
        elif any(amounts[k] != row[k] for k in COST_FIELDS):
            done[day] = {"mismatch": {k: [row[k], amounts[k]] for k in COST_FIELDS if amounts[k] != row[k]}}
        else:
            done[day] = {"detail": {k: amounts[k] for k in report.DETAIL_FIELDS}}
        progress.write_text(json.dumps(done))
        print(f"{i}/{len(traded)} {day} {'ok' if 'detail' in done[day] else 'MISMATCH'}", flush=True)
        time.sleep(pause)
    for row in rows:
        detail = done.get(row["date"], {}).get("detail")
        if detail:
            row.update(detail)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=report.DAILY_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    report.load_daily_csv(out)  # the same parser that serves the frontend must accept it
    mismatches = {d: v["mismatch"] for d, v in done.items() if "mismatch" in v}
    return {"rows": len(rows), "traded": len(traded), "with_detail": len(traded) - len(mismatches),
            "mismatches": mismatches}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--progress", type=Path, required=True)
    parser.add_argument("--pause", type=float, default=0.5, help="seconds between days")
    args = parser.parse_args()
    if args.out.resolve() in {report.daily_csv_path().resolve(), report.bundled_csv_path().resolve()}:
        raise SystemExit("Write to a scratch file, then review it before publishing")
    headers = alpaca_client.headers()
    with httpx.Client(base_url=alpaca_client.base_url(), headers=headers, timeout=30) as calendar_client, \
         httpx.Client(base_url="https://data.alpaca.markets", headers=headers, timeout=45) as data_client:
        summary = backfill(args.source, args.out, args.progress, data_client, calendar_client, args.pause)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
