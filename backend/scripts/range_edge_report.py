"""How range-edge's real prices compare with the backtest's (ADR-0032 section 5).

Reads the day files the live app records (strategies/qqq_range_edge/record.py) and adds what
the backtest uses: the last trade of the 10:30 minute, from Alpaca's market data. Run it by
hand, outside the app, after a day has ended:

    ../.venv/bin/python -m scripts.range_edge_report <folder with the day files>

It only reads. The prices it prints are real: they don't belong in the public repository."""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, time
from pathlib import Path

from scripts import _unused_db  # noqa: F401  (first: see there)
from app.strategies.qqq_range_edge.record import ET, load
from scripts.comparison_rules import MINUTE, Session, _nearest, occ

GOOD, STOP = 0.02, 0.03                 # dollars: the average shortfall's two marks
MIN_CREDIT, MIN_DAYS = 0.02, 10


def natural(day: dict, who: str, until: str = "99") -> float | None:
    """The first usable natural credit of the day's record, up to a time."""
    return next((s[who]["natural"] for s in day.get("entry") or []
                 if s[who]["usable"] and s["at"] <= until), None)


def backtest_credit(day: dict, strikes: tuple[float, float], options) -> float | None:
    """The backtest's 10:30 credit for these strikes (comparison_rules._spread)."""
    d = date.fromisoformat(day["day"])
    entry = datetime.combine(d, time(10, 30), ET)
    symbols = [occ("QQQ", d, day["right"], k) for k in strikes]
    bars = options(symbols, entry - 2 * MINUTE, entry + 2 * MINUTE)
    sold, bought = (_nearest(bars.get(s, []), entry, 90) for s in symbols)
    return round(sold["c"] - bought["c"], 2) if sold and bought else None


def row(day: dict, options) -> dict:
    """One recorded day with a signal, in numbers."""
    s, m = day["strikes"], day["main"]
    out = {"day": day["day"], "right": day["right"], "short": s["short"], "long": s["long"],
           "distance": s["distance"], "moved": s["moved"], "natural": natural(day, "edge"),
           "by_1031": natural(day, "edge", "10:31:00") is not None,
           "backtest": backtest_credit(day, (s["short"], s["long"]), options),
           "main_shortfall": None, "shortfall": None}
    if out["natural"] is not None and out["backtest"] is not None:
        out["shortfall"] = round(out["backtest"] - out["natural"], 2)
    main, main_back = natural(day, "main"), backtest_credit(day, (m["short"], m["long"]), options)
    if main is not None and main_back is not None:
        out["main_shortfall"] = round(main_back - main, 2)
    return out


def _average(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def summary(rows: list[dict]) -> dict:
    priced = [r["natural"] for r in rows if r["natural"] is not None]
    return {"days": len(rows),
            "compared": sum(r["shortfall"] is not None for r in rows),
            "shortfall": _average([r["shortfall"] for r in rows if r["shortfall"] is not None]),
            "main_shortfall": _average([r["main_shortfall"] for r in rows
                                        if r["main_shortfall"] is not None]),
            "usable_by_1031": sum(r["by_1031"] for r in rows),
            "small_credit": sum(n < MIN_CREDIT for n in priced),
            "moved": sum(r["moved"] > 0 for r in rows)}


def verdict(s: dict) -> str:
    if s["compared"] < MIN_DAYS:
        return f"Too early to judge: {s['compared']} of at least {MIN_DAYS} days."
    if s["shortfall"] <= GOOD:
        return "Within 2 cents on average: good."
    if s["shortfall"] > STOP:
        return "More than 3 cents on average: a reason not to switch it on."
    return "Between 2 and 3 cents on average: record 10 more days."


def _cents(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.1f}c"


def report(days: list[dict], options) -> str:
    rows = [row(d, options) for d in days if d.get("strikes")]
    lines = ["day         strikes      dist  moved  natural  backtest  shortfall  main's"]
    for r in rows:
        lines.append(f"{r['day']}  {r['right']} {r['short']:g}/{r['long']:g}  {r['distance']:>4}  "
                     f"{r['moved']:>5}  {_cents(r['natural']):>7}  {_cents(r['backtest']):>8}  "
                     f"{_cents(r['shortfall']):>9}  {_cents(r['main_shortfall']):>6}")
    s = summary(rows)
    lines += ["", f"Days with a signal: {s['days']}   without: {len(days) - len(rows)}",
              f"Average shortfall: {_cents(s['shortfall'])} over {s['compared']} days "
              f"(the main spread's: {_cents(s['main_shortfall'])})",
              f"Usable quotes by 10:31: {s['usable_by_1031']} of {s['days']} days",
              f"Credit under 2 cents: {s['small_credit']} days   moved out: {s['moved']} days",
              verdict(s)]
    errors = [d["day"] for d in days if d.get("state") == "error"]
    return "\n".join(lines + ([f"Ended early by an error: {', '.join(errors)}"] if errors else []))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("folder", type=Path)
    where = ap.parse_args(argv).folder
    days = [d for p in sorted(where.glob("????-??-??.json")) if (d := load(p))]
    if not days:
        print(f"No day files in {where}", file=sys.stderr)
        return 1
    import httpx

    from app.broker import account_mode, alpaca_client
    if account_mode.mode() != account_mode.PAPER:
        print("Refusing to run: research scripts use the paper keys only.", file=sys.stderr)
        return 1
    from scripts.refresh_comparison_backtest import DayData
    with httpx.Client(base_url="https://data.alpaca.markets", timeout=45,
                      headers=alpaca_client.headers()) as client:
        def options(symbols, start, end):
            close = start.replace(hour=16, minute=0)
            return DayData(Session(close), client, None, None).options(symbols, start, end)
        print(report(days, options))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
