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

A failed Alpaca read keeps the library's answer (it is the calendar of record) and
logs a warning. Read-only: one GET per day. Never raises.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from app.services import trading_calendar as tc

logger = logging.getLogger("trading.calendar")

CHECK_TIME = time(8, 0)      # ET: before the 09:15 account check and the 09:30 snapshot


async def _alpaca_session(d: date) -> tuple[bool, datetime | None] | None:
    """(Alpaca lists d as a session, its close) or None when it can't be read."""
    from app.broker import alpaca_client as ac
    if not ac.configured():
        return None
    try:
        rows = await ac.request("GET", "/v2/calendar",
                                params={"start": d.isoformat(), "end": d.isoformat()})
    except Exception as exc:  # noqa: BLE001 - keep the library's answer
        logger.warning("Alpaca calendar read failed for %s: %r", d, exc)
        return None
    rows = [r for r in (rows or []) if str(r.get("date")) == d.isoformat()]
    if not rows:
        return False, None
    hh, mm = (int(x) for x in str(rows[0].get("close", "16:00"))[:5].split(":"))
    return True, datetime.combine(d, time(hh, mm), tzinfo=tc.ET)


def _fmt(close: datetime | None) -> str:
    return "closed" if close is None else close.strftime("%H:%M")


async def check_day(d: date) -> str | None:
    """Cross-check ``d``; returns the mismatch text (alerted) or None."""
    if not tc.covered(d):
        return None
    read = await _alpaca_session(d)
    if read is None:
        return None
    alp_open, alp_close = read
    lib_close = tc.library_close(d)
    if lib_close == alp_close and (lib_close is not None) == alp_open:
        tc.clear_alpaca_override(d)
        return None
    used = min((c for c in (lib_close, alp_close) if c is not None), default=None) \
        if lib_close is not None and alp_open else None
    tc.set_alpaca_override(d, used)
    text = (f"Trading calendar mismatch for {d.isoformat()}: the exchange calendar says "
            f"{_fmt(lib_close)}, Alpaca says {_fmt(alp_close if alp_open else None)}; "
            f"using {'no session (closed)' if used is None else 'a close at ' + _fmt(used)}.")
    logger.error(text)
    await _report(text, d, lib_close, alp_close if alp_open else None, used)
    return text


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
    """At startup, then each weekday at CHECK_TIME ET: cross-check today. Never raises."""
    sleep = sleep or asyncio.sleep
    now_fn = now_fn or (lambda: datetime.now(tc.ET))
    first = True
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
            if today.weekday() < 5:
                await check_day(today)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never stop the loop
            logger.exception("Calendar cross-check crashed")
