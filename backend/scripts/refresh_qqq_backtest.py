"""Update the trading system's QQQ backtest one hour after the exchange close."""

from datetime import date, timedelta
import fcntl

import httpx

import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from app.services import qqq_backtest_report as report
from scripts.daily_backtest import exchange_sessions, load_seeded_rows, publish_rows, run_daily_refresh
from scripts.qqq_backtest_days import price_session
from scripts.qqq_fee_migration import migrate as migrate_taf


# Both series come from one replay: hold to expiry (the rule since 2026-12-16) and the
# previous 15:50 close, kept for comparison.
SERIES = (("hold", report.hold), ("close", report))


def _settled(row, day, through):
    return row and (row["status"] not in ("missing", "unresolved") or day < through - timedelta(days=7))


def refresh(through: date, calendar_client: httpx.Client, data_client: httpx.Client) -> bool:
    path = report.daily_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A QQQ daily refresh is already running.")
            return False
        # Once: re-price the published 15:50 rows with the FINRA TAF (real fees) before
        # seeding from the bundled snapshot, which already carries it.
        migrated = migrate_taf(path)
        if migrated:
            print(f"QQQ backtest: {migrated} stored rows re-priced with the FINRA TAF.", flush=True)
        rows = {name: load_seeded_rows(series.daily_csv_path(), series, through) for name, series in SERIES}
        # One calendar request detects missed sessions anywhere in the history.
        for session in exchange_sessions(calendar_client, report.PERIOD_START, through):
            day = date.fromisoformat(session["date"])
            due = [(name, series) for name, series in SERIES if not _settled(rows[name].get(day), day, through)]
            if not due:
                continue
            priced = price_session(data_client, session)
            for name, series in due:
                old, new = rows[name].get(day), priced[name]
                if new["date"] != session["date"]:
                    raise ValueError("QQQ replay returned a different session date")
                if old == new or (old and old["status"] == "unresolved" and new["status"] in ("missing", "skipped")):
                    continue
                rows[name][day] = new
                publish_rows(series.daily_csv_path(), rows[name], series)
                print(f"{day} {name} {new['status']} {new['net_pnl_usd'] or new['reason']}", flush=True)
        for name, _ in SERIES:
            if rows[name]:
                print(f"QQQ {name} backtest through {max(rows[name])}; checked calendar through {through}.")
        return all(rows[name].get(through, {}).get("status") in ("traded", "skipped") for name, _ in SERIES)


if __name__ == "__main__":
    run_daily_refresh(refresh)
