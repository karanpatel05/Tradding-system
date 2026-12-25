"""The morning cross-check of the trading calendar against Alpaca's (ADR-0027).

exchange_calendars knows the rules; an ad-hoc closure (a day of mourning, an early
close announced at short notice) may only be in Alpaca's GET /v2/calendar. Each
morning at CHECK_TIME (and at startup) today's session is read from Alpaca and
compared with the library:

* the same: nothing to do;
* Alpaca says closed, or closes earlier: the shared calendar takes the EARLIER close
  (closed beats open), and an alert says so;
* Alpaca closes later, or says open where the library says closed: the library stands
  (the earlier close again), with an alert.

Alpaca's answer is believed only when it is a well-formed list covering d-7..d+7 that
lists every one of the library's OTHER sessions in that window; an empty, short,
malformed or failed reply is a failed read: the library's answer stands, the read is
retried (1, 2, 4, 8, 16 min) and then alerted once. A "closed" answer is never applied
to a session that has already opened (alerted only). Read-only GETs. Never raises.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from app.services import trading_calendar as tc

logger = logging.getLogger("trading.calendar")

CHECK_TIME = time(8, 0)      # ET: before the 09:15 account check and the 09:30 snapshot


WINDOW = timedelta(days=7)          # read d-7..d+7, never d alone (CODE REVIEWER #234)
RETRIES = 5                         # a failed read is retried 1, 2, 4, 8, 16 min later
READ_FAILED = "read_failed"         # check_day's answer when Alpaca can't be believed


def _hhmm(value) -> time | None:
    try:
        hh, mm = (int(x) for x in str(value)[:5].split(":"))
        return time(hh, mm)
    except (TypeError, ValueError):
        return None


async def _alpaca_calendar(d: date) -> dict[date, tuple[time, time]] | None:
    """{session date: (open, close)} for d-7..d+7 from Alpaca, or None when the answer
    can't be believed: no Alpaca, an error, an empty or non-list reply, a row that
    doesn't parse, or a reply missing any of the library's OTHER sessions in the
    window (a short or reformatted reply must never read as "closed")."""
    from app.broker import alpaca_client as ac
    if not ac.configured():
        return None
    lo, hi = d - WINDOW, d + WINDOW
    try:
        rows = await ac.request("GET", "/v2/calendar",
                                params={"start": lo.isoformat(), "end": hi.isoformat()})
    except Exception as exc:  # noqa: BLE001 - keep the library's answer
        logger.warning("Alpaca calendar read failed for %s: %r", d, exc)
        return None
    if not isinstance(rows, list) or not rows:
        logger.warning("Alpaca calendar for %s..%s came back empty or malformed", lo, hi)
        return None
    out: dict[date, tuple[time, time]] = {}
    for r in rows:
        try:
            day = date.fromisoformat(str(r.get("date"))[:10])
        except (AttributeError, ValueError):
            logger.warning("Alpaca calendar row doesn't parse: %r", r)
            return None
        o, c = _hhmm(r.get("open")), _hhmm(r.get("close"))
        if o is None or c is None:
            logger.warning("Alpaca calendar row has no usable open/close: %r", r)
            return None
        out[day] = (o, c)
    others = [x for x in tc.sessions(lo, hi) if x != d]
    if not others or any(x not in out for x in others):
        logger.warning("Alpaca calendar for %s..%s lacks the exchange's other sessions; "
                       "not believed", lo, hi)
        return None
    return out


def _fmt(close: datetime | None) -> str:
    return "closed" if close is None else close.strftime("%H:%M")


async def check_day(d: date, now: datetime | None = None) -> str | None:
    """Cross-check ``d``: None when they agree (an earlier override is cleared), the
    mismatch text (journaled and alerted) when they don't, READ_FAILED when the shared
    calendar is unavailable or Alpaca's answer can't be believed (the library stands). The EARLIER close wins, except
    that a "closed" answer is never applied to a session that has already opened (a
    mid-day restart while a position is held): that is alerted only. A different open
    is reported, not applied (the shared calendar keeps the library's open)."""
    if not tc.covered(d):
        # The shared calendar has no build to compare with: not "done for today". Retry,
        # so an unscheduled early close isn't missed once the calendar recovers.
        logger.warning("Calendar cross-check for %s: the shared calendar is unavailable", d)
        return READ_FAILED
    cal = await _alpaca_calendar(d)
    if cal is None:
        return READ_FAILED
    now = now or datetime.now(tc.ET)
    alp = cal.get(d)
    alp_close = datetime.combine(d, alp[1], tzinfo=tc.ET) if alp else None
    alp_open = datetime.combine(d, alp[0], tzinfo=tc.ET) if alp else None
    lib_close = tc.library_close(d)
    lib_open = tc.library_open(d)
    if lib_close == alp_close and lib_open == alp_open:
        tc.clear_alpaca_override(d)
        return None
    used = (min(c for c in (lib_close, alp_close) if c is not None)
            if lib_close is not None and alp is not None else None)
    started = lib_open is not None and now >= lib_open
    applied = not (used is None and lib_close is not None and started)
    if applied:
        tc.set_alpaca_override(d, used)
    text = (f"Trading calendar mismatch for {d.isoformat()}: the exchange calendar says "
            f"{_session(lib_open, lib_close)}, Alpaca says {_session(alp_open, alp_close)}; "
            + (f"using {'no session (closed)' if used is None else 'a close at ' + _fmt(used)}."
               if applied else
               "NOT closing a session that has already opened (keeping the exchange "
               "calendar); check by hand."))
    logger.error(text)
    await _report(text, d, lib_close, alp_close, used if applied else lib_close)
    return text


def _session(open_: datetime | None, close: datetime | None) -> str:
    if close is None:
        return "closed"
    return f"{_fmt(open_)}-{_fmt(close)}" if open_ is not None else _fmt(close)


async def _report(text, d, lib_close, alp_close, used) -> None:
    data = {"date": d.isoformat(), "library": _fmt(lib_close), "alpaca": _fmt(alp_close),
            "used": _fmt(used)}
    try:
        from app.services.journal import log_event
        await log_event(text, category="system", level="error", data=data)
    except Exception:  # noqa: BLE001
        logger.exception("Calendar check journal write failed")
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert("calendar_mismatch", text, data), timeout=10)
    except Exception:  # noqa: BLE001
        logger.exception("Calendar check alert failed")


async def run_daily(now_fn=None, sleep=None) -> None:
    """At startup, then each weekday at CHECK_TIME ET: cross-check today, once per day.
    A failed read (Alpaca's, or no shared calendar to compare with) is retried 1, 2, 4,
    8 and 16 minutes later, then alerted once (calendar_check_failed). Never raises.

    The override lives in this process's memory (the trader-lock holder, the live
    service); an observer process serves the library's times, and a restart re-checks
    at startup."""
    sleep = sleep or asyncio.sleep
    now_fn = now_fn or (lambda: datetime.now(tc.ET))
    first = True
    last: date | None = None
    while True:
        now = now_fn()
        if not first:
            target = datetime.combine(now.date(), CHECK_TIME, tc.ET)
            if now >= target:
                target += timedelta(days=1)
            await sleep(max(1.0, target.timestamp() - now_fn().timestamp()))
        first = False
        try:
            today = now_fn().date()
            if today.weekday() >= 5 or today == last:
                continue                      # a weekend, or an early wake: once a day
            last = today
            for attempt in range(RETRIES + 1):
                if await check_day(today, now_fn()) != READ_FAILED:
                    break
                if attempt == RETRIES:
                    await _failed(today)
                    break
                await sleep(60.0 * 2 ** attempt)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never stop the loop
            logger.exception("Calendar cross-check crashed")


async def _failed(d: date) -> None:
    if tc.covered(d):
        text = (f"Couldn't read Alpaca's calendar for {d.isoformat()} after {RETRIES + 1} "
                "tries; the exchange calendar stands for today.")
    else:
        text = (f"The shared trading calendar is unavailable: {d.isoformat()} wasn't checked "
                f"against Alpaca's after {RETRIES + 1} tries, and is treated as closed until "
                "the calendar recovers. An unscheduled early close today would be missed.")
    logger.warning(text)
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert("calendar_check_failed", text,
                                          {"date": d.isoformat()}), timeout=10)
    except Exception:  # noqa: BLE001
        logger.exception("Calendar check alert failed")
