"""Update the trading system's SPY backtest one hour after the exchange close."""

from datetime import date, timedelta
import fcntl

import httpx

from app.services import spy_research_report as report
from scripts.daily_backtest import exchange_sessions, load_seeded_rows, publish_rows, run_daily_refresh
from scripts.spy_research_days import price_session


def daily_row(day: date, amounts: dict[str, str] | None) -> dict[str, str]:
    row = dict.fromkeys(report.DAILY_FIELDS, "")
    row.update(date=day.isoformat(), contracts="1" if amounts else "0")
    row.update(zip(("wing_width", "stop_multiple", "full_bid_ask_spread"), report.DAILY_SETTINGS, strict=True))
    if amounts:
        row.update(amounts)
    return row


def refresh(through: date, calendar_client: httpx.Client, data_client: httpx.Client) -> bool:
    path = report.daily_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A SPY daily refresh is already running.")
            return False
        rows = load_seeded_rows(path, report, through)
        last = max(rows, default=report.PERIOD_START - timedelta(days=1))
        # Revisit recent entry gaps in case the provider backfills delayed bars.
        gaps = {day for day, row in rows.items()
                if through - timedelta(days=7) <= day <= through and row["contracts"] == "0"}
        start = min({last + timedelta(days=1)} | gaps)
        for session in exchange_sessions(calendar_client, start, through):
            day = date.fromisoformat(session["date"])
            if day in rows and day not in gaps:
                continue
            amounts, reason = price_session(data_client, session)
            if amounts is None and not reason:
                raise ValueError(f"Missing both a result and an entry-gap reason for {day}")
            row = daily_row(day, amounts)
            if rows.get(day) != row:
                rows[day] = row
                publish_rows(path, rows, report)
            print(f"{day} {reason or row['net_pnl_usd']}", flush=True)

        if rows:
            print(f"SPY daily backtest through {max(rows)}; checked calendar through {through}.")
        return rows.get(through, {}).get("contracts") == "1"


if __name__ == "__main__":
    run_daily_refresh(refresh)
