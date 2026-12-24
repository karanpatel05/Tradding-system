"""The one NYSE trading calendar (ADR-0027): sessions, opens and closes, half days.

Backed by ``exchange_calendars``' XNYS calendar (pinned in constraints.txt), built with
EXPLICIT bounds: from ``FIRST_DAY`` (before the earliest backtest data) to the build
day plus two years (``HORIZON_YEARS``). The build is cached per ET date and redone on
the first call after each ET date change, so the far end rolls forward on its own.
Inside the range it is the only source of which days trade and when they close; half
days close at 13:00. Outside it (or if the build fails) the calendar fails CLOSED: not
a trading day, with a reason. ``horizon_problem`` / ``run_horizon_check`` alert each
morning if today + 30 days is out of range or the lookup fails.

Holiday RULES live in the library: a rule change (a new federal holiday, a changed
observance) needs an exchange_calendars version bump in constraints.txt. BACKEND
watches its releases quarterly. Ad-hoc closures the library doesn't know yet (a
national day of mourning announced at short notice) are caught by the morning check
against Alpaca's own calendar, which keeps the earlier close.

The old hand lists (services/market.py NYSE_HOLIDAYS, the iron fly's) are kept only as
a test cross-check (tests/test_trading_calendar.py).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

logger = logging.getLogger("trading.calendar")

ET = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
FIRST_DAY = date(2000, 1, 3)
HORIZON_YEARS = 2
ALERT_LEAD_DAYS = 30
CHECK_TIME = time(8, 0)          # ET, weekdays: the morning horizon check

_warned: set[int] = set()
# Alpaca's own reading of a day, set by services/calendar_check.py when it disagrees
# with the library: None = Alpaca says closed. The EARLIER close wins (ADR-0027).
_alpaca: dict[date, datetime | None] = {}


def set_alpaca_override(d: date, close: datetime | None) -> None:
    _alpaca[d] = close


def clear_alpaca_override(d: date) -> None:
    _alpaca.pop(d, None)


def _today() -> date:
    return datetime.now(ET).date()


def _plus_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:            # Feb 29 → Feb 28
        return d.replace(year=d.year + years, day=28)


def last_day(build: date | None = None) -> date:
    """The far end of the calendar built on ``build`` (default: today, ET)."""
    return _plus_years(build or _today(), HORIZON_YEARS)


@lru_cache(maxsize=1)
def _build(build: date):
    """XNYS for FIRST_DAY..build+2y; None when the library fails (fail closed)."""
    try:
        import exchange_calendars as xc
        return xc.get_calendar("XNYS", start=FIRST_DAY.isoformat(),
                               end=last_day(build).isoformat())
    except Exception:  # noqa: BLE001 — a broken calendar must close, not crash callers
        logger.exception("Trading calendar: building XNYS failed; every day is treated "
                         "as closed (fail closed)")
        return None


def _xnys():
    return _build(_today())


def _span():
    """(first, last) session the current build answers for, or None if it failed.
    The library refuses dates after its last session, so a build ending on a weekend
    or holiday answers up to the session before it."""
    cal = _xnys()
    if cal is None:
        return None
    return cal.first_session.date(), cal.last_session.date()


def covered(d: date) -> bool:
    """The calendar has data for this day (else every question fails closed)."""
    span = _span()
    return span is not None and span[0] <= d <= span[1]


def _library_session(d: date) -> bool:
    return bool(_xnys().is_session(d.isoformat()))


def library_close(d: date) -> datetime | None:
    """The library's close alone (no Alpaca override): for the cross-check."""
    if not covered(d) or not _library_session(d):
        return None
    return _xnys().session_close(d.isoformat()).tz_convert(ET).to_pydatetime()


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
    span = _span()
    if span is None:
        return []
    lo, hi = max(start, span[0]), min(end, span[1])
    if lo > hi:
        return []
    days = [s.date() for s in _xnys().sessions_in_range(lo.isoformat(), hi.isoformat())]
    return [d for d in days if not (d in _alpaca and _alpaca[d] is None)]


def horizon_problem(today: date | None = None) -> str | None:
    """None when today + 30 days resolves; else what is wrong, in words."""
    ahead = (today or _today()) + timedelta(days=ALERT_LEAD_DAYS)
    try:
        if not covered(ahead):
            return (f"the trading calendar has no data for {ahead.isoformat()} "
                    f"({ALERT_LEAD_DAYS} days ahead); those days would be treated as "
                    "closed")
        is_trading_day(ahead)
        session_close(ahead)
    except Exception as exc:  # noqa: BLE001
        return f"the trading calendar failed for {ahead.isoformat()}: {exc!r}"
    return None


async def check_horizon() -> str | None:
    problem = horizon_problem()
    if problem:
        logger.error("Trading calendar: %s", problem)
        from app.services.alerts import send_alert
        await send_alert("calendar_horizon", problem, {"lead_days": ALERT_LEAD_DAYS})
    return problem


def _next_check(now: datetime) -> datetime:
    at = now.replace(hour=CHECK_TIME.hour, minute=CHECK_TIME.minute, second=0,
                     microsecond=0)
    if at <= now:
        at += timedelta(days=1)
    while at.weekday() >= 5:
        at += timedelta(days=1)
    return at


async def run_horizon_check() -> None:
    """At startup, then each weekday at 08:00 ET. Never raises (except cancel)."""
    while True:
        try:
            await check_horizon()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Trading calendar: the horizon check failed")
        now = datetime.now(ET)
        await asyncio.sleep(max(1.0, (_next_check(now) - now).total_seconds()))
