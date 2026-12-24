"""The one NYSE trading calendar (ADR-0027): sessions, opens and closes, half days.

Backed by ``exchange_calendars``' XNYS calendar (pinned in constraints.txt), built with
EXPLICIT bounds: from ``FIRST_DAY`` (before the earliest backtest data) to the build
day plus two years (``HORIZON_YEARS``). The build is cached per ET date and redone on
the first call after each ET date change, so the far end rolls forward on its own.
Inside the range it is the only source of which days trade and when they close; half
days close at 13:00. Outside it the calendar fails CLOSED: not a trading day, with a
reason. Only a successful build is cached: a failed one is retried after 30 s (doubling
to 5 min), and meanwhile the last good build keeps serving (it reaches its build day
+ 2 y); with no good build at all every day fails closed. One alert per failure
episode (calendar_build_failed) and one on recovery (calendar_build_recovered).
``horizon_problem`` / ``run_horizon_check`` alert each
morning if today + 30 days is out of range or the lookup fails.

Holiday RULES live in the library: a rule change (a new federal holiday, a changed
observance) needs an exchange_calendars version bump in constraints.txt. BACKEND
watches its releases quarterly. Ad-hoc closures the library doesn't know yet (a
national day of mourning announced at short notice) are for the morning check against
Alpaca's own calendar (ADR-0027 part 2, a separate change), which keeps the earlier
close.

services/market.py's old NYSE_HOLIDAYS hand list is gone; the 2024-2027 hand lists
live on as a test cross-check (tests/test_trading_calendar.py). The iron fly's own
calendar moves onto this module separately (XSP).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
import threading
import time as time_mod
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
NEXT_SCAN_DAYS = 14              # longest NYSE closure since 2000 is 4 weekdays (2001-09)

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


RETRY_FIRST_S = 30.0              # a failed build is retried after 30 s, doubling...
RETRY_MAX_S = 300.0               # ...up to 5 min; failing closed only meanwhile

# Only a SUCCESSFUL build is kept: (ET build day, calendar). A failed rebuild never
# throws it away: yesterday's build (which reaches build day + 2 y) keeps serving.
_good: tuple[date, object] | None = None
_retry_at: float | None = None    # time.monotonic() before which no rebuild is tried
_backoff = 0.0
_failing = False                  # inside a failure episode (one alert per episode)
_lock = threading.Lock()


def _build(build: date):
    """XNYS for FIRST_DAY..build+2y. Raises on failure (the caller handles it)."""
    import exchange_calendars as xc
    return xc.get_calendar("XNYS", start=FIRST_DAY.isoformat(),
                           end=last_day(build).isoformat())


def _reset() -> None:
    """Forget every build and failure (tests)."""
    global _good, _retry_at, _backoff, _failing
    with _lock:
        _good, _retry_at, _backoff, _failing = None, None, 0.0, False


def _alert(kind: str, message: str) -> None:
    from app.services.alerts import fire_alert
    fire_alert(kind, message)


def _xnys():
    """Today's build; else the last good one while a rebuild fails or backs off; None
    only when no build has ever succeeded (fail closed)."""
    global _good, _retry_at, _backoff, _failing
    today = _today()
    with _lock:
        if _good is not None and _good[0] == today:
            return _good[1]
        if _retry_at is not None and time_mod.monotonic() < _retry_at:
            return _good[1] if _good else None
        try:
            cal = _build(today)
        except Exception as exc:  # noqa: BLE001 — a broken calendar closes, never crashes
            _backoff = min(RETRY_MAX_S, _backoff * 2 if _backoff else RETRY_FIRST_S)
            _retry_at = time_mod.monotonic() + _backoff
            serving = (f"the build of {_good[0].isoformat()} keeps serving" if _good
                       else "every day is treated as closed (fail closed)")
            logger.exception("Trading calendar: building XNYS failed; %s; retry in %.0f s",
                             serving, _backoff)
            if not _failing:
                _failing = True
                _alert("calendar_build_failed",
                       f"Trading calendar build failed ({exc!r}); {serving}; retrying")
            return _good[1] if _good else None
        _good, _retry_at, _backoff = (today, cal), None, 0.0
        if _failing:
            _failing = False
            logger.warning("Trading calendar: build recovered (%s)", today.isoformat())
            _alert("calendar_build_recovered",
                   f"Trading calendar build recovered for {today.isoformat()}")
        return cal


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


def library_open(d: date) -> datetime | None:
    """The library's open alone (no Alpaca override): for the cross-check."""
    if not covered(d) or not _library_session(d):
        return None
    return _xnys().session_open(d.isoformat()).tz_convert(ET).to_pydatetime()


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
    if _xnys() is None:
        return "trading calendar unavailable (build failed; fail closed)"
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


def _next(now: datetime, pick) -> datetime | None:
    """The first ``pick(day)`` strictly after ``now``, scanning forward from today (ET).
    None (fail closed) as soon as a day without calendar data is reached."""
    now = now.astimezone(ET)
    d = now.date()
    for _ in range(NEXT_SCAN_DAYS):
        if not covered(d):
            _uncovered(d)
            return None
        at = pick(d)
        if at is not None and at > now:
            return at
        d += timedelta(days=1)
    return None


def next_session_close(now: datetime | None = None) -> datetime | None:
    """The first session close strictly after ``now`` (ET, aware; 13:00 on a half day),
    skipping weekends and holidays; None past the calendar's end (fail closed)."""
    return _next(now or datetime.now(ET), session_close)


def next_session_open(now: datetime | None = None) -> datetime | None:
    """The first session open strictly after ``now`` (ET, aware), as above."""
    return _next(now or datetime.now(ET), session_open)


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
        await asyncio.sleep(max(1.0, _next_check(now).timestamp() - now.timestamp()))
