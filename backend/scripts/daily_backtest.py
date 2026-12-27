"""Exchange dates and atomic CSV publication for trading-system backtests."""

import argparse
import csv
from decimal import Decimal
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import tempfile
from time import sleep

import httpx

import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from app.broker import alpaca_client
from app.strategies.iron_fly.calendar import ET


def exchange_sessions(client: httpx.Client, start: date, end: date) -> list[dict]:
    if start > end:
        return []
    response = client.get("/v2/calendar", params={"start": start.isoformat(), "end": end.isoformat()})
    response.raise_for_status()
    sessions = response.json()
    if not isinstance(sessions, list):
        raise ValueError("Alpaca returned an invalid trading calendar")
    previous = start - timedelta(days=1)
    for session in sessions:
        day = date.fromisoformat(session["date"])
        if not previous < day <= end or time.fromisoformat(session["open"]) >= time.fromisoformat(session["close"]):
            raise ValueError("Unexpected session in the Alpaca trading calendar")
        previous = day
    return sessions


def refresh_after_close(refresh, calendar_client, data_client, *, scheduled: bool) -> None:
    while True:
        now = datetime.now(ET)
        day = now.date()
        sessions = exchange_sessions(calendar_client, day, day)
        if not sessions:
            refresh(day, calendar_client, data_client)  # catch up through the last session
            return
        close = datetime.combine(day, time.fromisoformat(sessions[0]["close"]), ET)
        due = close + timedelta(hours=1)
        if now >= due:
            complete = refresh(day, calendar_client, data_client)
            if scheduled and not complete:
                # The installed job retries unsuccessful runs if bars are delayed.
                raise RuntimeError(f"The {day} backtest is pending a complete session result.")
            return

        refresh(day - timedelta(days=1), calendar_client, data_client)
        if not scheduled:
            return
        print(f"Waiting to publish the {day} session at {due:%H:%M %Z}.", flush=True)
        # Recheck wall time after sleep/wake, including a wake on a later trading day.
        while (remaining := (due - datetime.now(ET)).total_seconds()) > 0:
            sleep(min(remaining, 60))


def run_daily_refresh(refresh) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheduled", action="store_true",
                        help="Catch up, then wait for today's close plus one hour.")
    args = parser.parse_args()
    headers = alpaca_client.headers()
    with httpx.Client(base_url=alpaca_client.base_url(), headers=headers, timeout=30) as calendar_client, \
         httpx.Client(base_url="https://data.alpaca.markets", headers=headers, timeout=45) as data_client:
        refresh_after_close(refresh, calendar_client, data_client, scheduled=args.scheduled)


def load_rows(path: Path, report) -> dict[date, dict]:
    report.load_daily_csv(path)
    with path.open(newline="", encoding="utf-8") as data:
        reader = csv.DictReader(data)
        # A report may still read an older header (e.g. SPY before its leg columns);
        # rows are widened to the current columns so the next publish writes them.
        if tuple(reader.fieldnames or ()) not in getattr(report, "ACCEPTED_HEADERS", (report.DAILY_FIELDS,)):
            raise ValueError("Unexpected daily backtest CSV columns")
        blank = dict.fromkeys(report.DAILY_FIELDS, "")
        return {date.fromisoformat(row["date"]): blank | row for row in reader}


def load_seeded_rows(path: Path, report, through: date) -> dict[date, dict]:
    """Fill unpublished dates from the bundled snapshot under the refresh lock."""
    rows = load_rows(path, report) if path.exists() else {}
    bundled = report.bundled_csv_path()
    if bundled.is_file():
        seeded = load_rows(bundled, report)
        additions = {day: row for day, row in seeded.items()
                     if day <= through and day not in rows}
        # Fill detail columns a published row lacks (rows written before they
        # existed) from the bundled row for the same day, only when both price
        # that day to the same gross and net P&L.
        detail = getattr(report, "DETAIL_FIELDS", ())
        filled = {day: rows[day] | {k: seeded[day][k] for k in detail}
                  for day in rows.keys() & seeded.keys()
                  if detail and not any(rows[day][k] for k in detail)
                  and any(seeded[day][k] for k in detail)
                  and all(rows[day][k] and seeded[day][k]
                          and Decimal(rows[day][k]) == Decimal(seeded[day][k])
                          for k in ("gross_pnl_usd", "net_pnl_usd"))}
        if additions or filled:
            rows.update(additions)
            rows.update(filled)
            publish_rows(path, rows, report)
    return rows


def publish_rows(path: Path, rows: dict, report) -> None:
    # Replace only after the same parser that serves the frontend accepts the export.
    with tempfile.NamedTemporaryFile(mode="w", newline="", encoding="utf-8", dir=path.parent,
                                     delete=False) as data:
        temp_path = Path(data.name)
        try:
            writer = csv.DictWriter(data, fieldnames=report.DAILY_FIELDS)
            writer.writeheader()
            writer.writerows(rows[day] for day in sorted(rows))
            data.flush()
            os.fsync(data.fileno())
            report.load_daily_csv(temp_path)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def historical_bars(client, path, **params):
    """Alpaca pages across all requested symbols; only a successful final page completes the query."""
    result = {}
    seen = set()
    while True:
        response = client.get(path, params=params)
        response.raise_for_status()
        page = response.json()
        for symbol, bars in (page["bars"] or {}).items():
            result.setdefault(symbol, []).extend(bars)
        token = page.get("next_page_token")
        if not token:
            return result
        if token in seen:
            raise ValueError("Repeated Alpaca bar pagination token")
        seen.add(token)
        params["page_token"] = token
