"""Build the hold-to-expiry QQQ series from an existing 15:50-close CSV (one-time, by hand).

The hold series needs each day's settlement close, which the 15:50 rows do not store, so
every day that opened a spread is replayed once from Alpaca's historical bars (read-only
market data, the same requests the nightly refresh makes), throttled and sequential.
Days without a spread are copied: the entry is identical in both series.

The replay also re-prices the 15:50 row; any day where it no longer matches the base CSV
is listed (a check that the shared entry and the old exit are unchanged).

    python -m scripts.build_qqq_hold_snapshot BASE.csv OUT.csv

Write OUT to a scratch path and copy it into the bundle afterwards: the CLI takes no
refresh lock, so never point it at the runtime cache (history_cache_dir) the nightly
refresh publishes to.
"""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
import time

import httpx

import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from app.broker import alpaca_client
from app.services import qqq_backtest_report as report
from scripts.daily_backtest import exchange_sessions, load_rows, publish_rows
from scripts.qqq_backtest_days import price_session

PAUSE_SECONDS = 0.8   # two data requests per day: about 150 requests a minute at most


def _price(client, session, attempts=5):
    for attempt in range(attempts):
        try:
            return price_session(client, session)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 429 or attempt == attempts - 1:
                raise
            time.sleep(30)


def build(base: Path, out: Path, calendar_client, data_client) -> list[str]:
    rows = load_rows(base, report)
    first, last = min(rows), max(rows)
    sessions = {date.fromisoformat(s["date"]): s for s in exchange_sessions(calendar_client, first, last)}
    hold, drift = {}, []
    for day, old in sorted(rows.items()):
        if old["status"] not in ("traded", "unresolved"):
            hold[day] = old
            continue
        priced = _price(data_client, sessions[day])
        hold[day] = priced["hold"]
        if priced["close"] != old:
            drift.append(day.isoformat())
        time.sleep(PAUSE_SECONDS)
    publish_rows(out, hold, report.hold)
    return drift


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("base", type=Path, help="15:50-close CSV to follow (read only)")
    parser.add_argument("out", type=Path, help="hold-to-expiry CSV to write")
    args = parser.parse_args()
    headers = alpaca_client.headers()
    with httpx.Client(base_url=alpaca_client.base_url(), headers=headers, timeout=30) as calendar_client, \
         httpx.Client(base_url="https://data.alpaca.markets", headers=headers, timeout=45) as data_client:
        drift = build(args.base, args.out, calendar_client, data_client)
    print(f"Wrote {args.out}. 15:50 rows that re-priced differently: {len(drift)} {drift}")


if __name__ == "__main__":
    main()
