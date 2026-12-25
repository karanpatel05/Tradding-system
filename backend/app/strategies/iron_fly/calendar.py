"""US equity session calendar for the XSP iron fly: a thin wrapper over the shared
NYSE (XNYS) calendar, app.services.trading_calendar (ADR-0027, user 2026-12-24: trade
every trading day, half days included). The hand-kept holiday and early-close lists
are gone; every caller (the runner, backtests, the streamer, the ledger, market and
QQQ's report) keeps this module's API and now follows XNYS.

Still fails CLOSED: a day the shared calendar has no data for is not a trading day,
so the strategy skips rather than guessing. The 0DTE contract's own
``stops_trading_at`` is still cross-checked at entry and the earlier of the two
closes wins (runner._plan).
"""
from __future__ import annotations

from datetime import date, datetime

from app.services import trading_calendar as _tc

ET = _tc.ET
REGULAR_CLOSE = _tc.REGULAR_CLOSE
EARLY_CLOSE = _tc.EARLY_CLOSE


def calendar_configured(d: date) -> bool:
    return _tc.covered(d)


def is_trading_day(d: date) -> bool:
    return _tc.is_trading_day(d)


def is_early_close(d: date) -> bool:
    return _tc.is_early_close(d)


def close_time(d: date) -> datetime | None:
    """The session close (ET, aware; 13:00 on a half day) or None when not a trading
    day."""
    return _tc.session_close(d)


def skip_reason(d: date) -> str | None:
    """None on a trading day, else "weekend", "exchange holiday", "closed per Alpaca's
    calendar (the exchange calendar says open)", "exchange calendar has no data for
    YYYY-MM-DD (fail closed)" or "trading calendar unavailable (build failed; fail
    closed)"."""
    return _tc.skip_reason(d)
