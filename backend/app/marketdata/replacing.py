"""May a reader of candles that is no strategy (a chart, a backtest price, XSP's settlement value)
have the shared price connection replaced, because its candle channel is dead? Seldom: it takes
everybody's prices away for a moment. The streamer asks only when it matters; it knows nothing
of strategies itself. QQQ's own bars have their own rule (``TastytradeSpreadFeed.minute_bars``).

What can't be read means no."""
from __future__ import annotations

import logging
import time
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger("trading.marketdata")

ET = ZoneInfo("America/New_York")
EVERY = 300.0                                   # seconds, for all these readers together
_last = -EVERY
# A QQQ day that may have an order working, or send one at any moment. One that is only held to
# its expiry needs no price. The fly needs them for as long as it holds anything.
_QQQ_BUSY = frozenset({"pending", "entering", "closing", "error"})
_XSP_FLAT = frozenset({"settled", "closed", "skipped", "missed", "failed"})


def _now() -> datetime:
    return datetime.now(ET)


def _quiet(now: datetime) -> bool:
    """Not around QQQ's entry, nor around the close."""
    from app.services import trading_calendar
    day = now.date()
    if not trading_calendar.covered(day):
        return False
    close = trading_calendar.session_close(day)
    if close is None:                           # no session today
        return True
    if clock_time(10, 25) <= now.time() < clock_time(10, 40):
        return False
    return not close - timedelta(minutes=20) <= now < close + timedelta(minutes=5)


async def _nobody_needs_prices(day) -> bool:
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models import IronFlySession, QqqSpreadSession
    async with session_scope() as s:
        qqq = (await s.execute(select(QqqSpreadSession.status, QqqSpreadSession.data).where(
            QqqSpreadSession.session_date == day))).all()
        fly = (await s.execute(select(IronFlySession.status).where(
            IronFlySession.session_date == day))).scalars().all()
    return (all(status not in _QQQ_BUSY and not (data or {}).get("entry_working")
                and not (data or {}).get("unsettled") for status, data in qqq)
            and all(status in _XSP_FLAT for status in fly))


async def others_may() -> bool:
    """Yes at most once in ``EVERY`` seconds."""
    global _last
    if time.monotonic() - _last < EVERY:
        return False
    try:
        now = _now()
        if not _quiet(now) or not await _nobody_needs_prices(now.date()):
            return False
    except Exception:  # noqa: BLE001
        logger.warning("Can't tell whether a strategy needs prices: the connection stays", exc_info=True)
        return False
    if time.monotonic() - _last < EVERY:        # somebody else was told yes meanwhile
        return False
    _last = time.monotonic()
    return True
