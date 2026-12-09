"""Update the trading system's QQQ backtest one hour after the exchange close."""

from datetime import date, timedelta
import fcntl

import httpx

from app.services import qqq_backtest_report as report
from scripts.daily_backtest import exchange_sessions, load_seeded_rows, publish_rows, run_daily_refresh
from scripts.qqq_backtest_days import price_session
from scripts.qqq_fee_migration import migrate as migrate_taf


def refresh(through: date, calendar_client: httpx.Client, data_client: httpx.Client) -> bool:
    path = report.daily_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A QQQ daily refresh is already running.")
            return False
        # Once: re-price the published rows with the FINRA TAF (real fees) before
        # seeding from the bundled snapshot, which already carries it.
        migrated = migrate_taf(path)
        if migrated:
            print(f"QQQ backtest: {migrated} stored rows re-priced with the FINRA TAF.", flush=True)
        rows = load_seeded_rows(path, report, through)
        # One calendar request detects missed sessions anywhere in the history.
        for session in exchange_sessions(calendar_client, report.PERIOD_START, through):
            day = date.fromisoformat(session["date"])
            old = rows.get(day)
            if old and (old["status"] not in ("missing", "unresolved") or day < through - timedelta(days=7)):
                continue
            new = price_session(data_client, session)
            if new["date"] != session["date"]:
                raise ValueError("QQQ replay returned a different session date")
            if old == new or (old and old["status"] == "unresolved" and new["status"] in ("missing", "skipped")):
                continue
            rows[day] = new
            publish_rows(path, rows, report)
            print(f"{day} {new['status']} {new['net_pnl_usd'] or new['reason']}", flush=True)
        if rows:
            print(f"QQQ daily backtest through {max(rows)}; checked calendar through {through}.")
        return rows.get(through, {}).get("status") in ("traded", "skipped")


if __name__ == "__main__":
    run_daily_refresh(refresh)
