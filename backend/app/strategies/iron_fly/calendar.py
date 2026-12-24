"""US equity session calendar for the XSP iron fly: a thin view of the shared NYSE
calendar (app/services/trading_calendar.py, ADR-0027).

Fails CLOSED where the shared calendar has no data: such a day is not a trading day, so
the strategy skips rather than guessing. Half days close at 13:00. The 0DTE contract's
own ``stops_trading_at`` is cross-checked at entry and the earlier of the two closes
wins.
"""
from __future__ import annotations

from datetime import date, datetime

from app.services import trading_calendar as tc
from app.services.trading_calendar import EARLY_CLOSE, ET, REGULAR_CLOSE  # noqa: F401


def calendar_configured(d: date) -> bool:
    return tc.covered(d)


def is_trading_day(d: date) -> bool:
    return tc.is_trading_day(d)


def is_early_close(d: date) -> bool:
    return tc.is_early_close(d)


def close_time(d: date) -> datetime | None:
    """The session close (ET, aware) or None when not a trading day."""
    return tc.session_close(d)


def skip_reason(d: date) -> str | None:
    return tc.skip_reason(d)
