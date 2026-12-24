"""The one NYSE trading calendar (ADR-0027): sessions, opens and closes, half days.

Backed by ``exchange_calendars``' XNYS calendar (pinned in constraints.txt), built once
for a fixed range (``FIRST_DAY`` to ``LAST_DAY``). Inside that range it is the only
source of which days trade and when they close; half days close at 13:00. Outside it
the library has no data and the calendar fails CLOSED: not a trading day, with a
reason. Ad-hoc closures the library doesn't know yet (a national day of mourning
announced at short notice) are caught by the morning check against Alpaca's own
calendar, which keeps the earlier close.

The old hand lists (strategies/iron_fly/calendar.py, services/market.py NYSE_HOLIDAYS)
are kept only as a test cross-check (tests/test_trading_calendar.py).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo

logger = logging.getLogger("trading.calendar")

ET = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
FIRST_DAY = date(2000, 1, 3)
LAST_DAY = date(2040, 12, 31)

_warned: set[int] = set()
# Alpaca's own reading of a day, set by services/calendar_check.py when it disagrees
# with the library: None = Alpaca says closed. The EARLIER close wins (ADR-0027).
_alpaca: dict[date, datetime | None] = {}


def set_alpaca_override(d: date, close: datetime | None) -> None:
    _alpaca[d] = close


def clear_alpaca_override(d: date) -> None:
    _alpaca.pop(d, None)


def _library_session(d: date) -> bool:
    return bool(_xnys().is_session(d.isoformat()))


def library_close(d: date) -> datetime | None:
    """The library's close alone (no Alpaca override): for the cross-check."""
    if not covered(d) or not _library_session(d):
        return None
    return _xnys().session_close(d.isoformat()).tz_convert(ET).to_pydatetime()


@lru_cache(maxsize=1)
def _xnys():
    import exchange_calendars as xc
    return xc.get_calendar("XNYS", start=FIRST_DAY.isoformat(), end=LAST_DAY.isoformat())


def covered(d: date) -> bool:
    """The calendar has data for this day (else every question fails closed)."""
    return FIRST_DAY <= d <= LAST_DAY


def _uncovered(d: date) -> None:
    if d.year not in _warned:
        _warned.add(d.year)
        logger.error("Trading calendar: no exchange data for %d; those days are treated "
                     "as closed (fail closed)", d.year)


def is_trading_day(d: date) -> bool:
    if not covered(d):
        _uncovered(d)
        return False
    if d in _alpaca and _alpaca[d] is None:
        return False                     # Alpaca says closed: the earlier "close" wins
    return _library_session(d)


def session_open(d: date) -> datetime | None:
    """The session's open (ET, aware), or None when it doesn't trade."""
    if not is_trading_day(d):
        return None
    return _xnys().session_open(d.isoformat()).tz_convert(ET).to_pydatetime()


def session_close(d: date) -> datetime | None:
    """The session's close (ET, aware; 13:00 on a half day), or None when it doesn't
    trade."""
    if not is_trading_day(d):
        return None
    close = _xnys().session_close(d.isoformat()).tz_convert(ET).to_pydatetime()
    alpaca = _alpaca.get(d)
    return min(close, alpaca) if alpaca is not None else close


def is_early_close(d: date) -> bool:
    close = session_close(d)
    return close is not None and close.timetz().replace(tzinfo=None) < REGULAR_CLOSE


def skip_reason(d: date) -> str | None:
    """Why ``d`` doesn't trade, in words; None when it does."""
    if not covered(d):
        return f"exchange calendar has no data for {d.isoformat()} (fail closed)"
    if d.weekday() >= 5:
        return "weekend"
    if d in _alpaca and _alpaca[d] is None and _library_session(d):
        return "closed per Alpaca's calendar (the exchange calendar says open)"
    if not is_trading_day(d):
        return "exchange holiday"
    return None


def sessions(start: date, end: date) -> list[date]:
    """Every trading day from ``start`` to ``end`` inclusive (the covered part only)."""
    lo, hi = max(start, FIRST_DAY), min(end, LAST_DAY)
    if lo > hi:
        return []
    days = [s.date() for s in _xnys().sessions_in_range(lo.isoformat(), hi.isoformat())]
    return [d for d in days if not (d in _alpaca and _alpaca[d] is None)]
