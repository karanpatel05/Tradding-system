"""Exchange dates and atomic CSV publication for trading-system backtests."""

import csv
from decimal import Decimal
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import tempfile

import httpx

from app.strategies.xsp_iron_fly.calendar import ET


def previous_date(now: datetime) -> date:
    return now.astimezone(ET).date() - timedelta(days=1)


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
