"""May a reader of candles that is no strategy (a chart, a backtest price, XSP's settlement value)
have the shared price connection replaced, because its candle channel is dead? Only when no order
can work: from 5 minutes after the close until 09:25 ET on the next trading day. It takes
everybody's prices away for a moment. The streamer asks only when it matters. QQQ's own bars have
their own rule (``TastytradeSpreadFeed.minute_bars``)."""
from __future__ import annotations

import time
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
EVERY = 300.0                                   # seconds, for all these readers together
_last = -EVERY


def _now() -> datetime:
    return datetime.now(ET)


def _no_order_can_work(now: datetime) -> bool:
    from app.services import trading_calendar
    if not trading_calendar.covered(now.date()):
        return False                            # it isn't known whether today trades
    close = trading_calendar.session_close(now.date())
    return close is None or now.time() < clock_time(9, 25) or now >= close + timedelta(minutes=5)


def others_may() -> bool:
    """Yes at most once in ``EVERY`` seconds."""
    global _last
    if time.monotonic() - _last < EVERY or not _no_order_can_work(_now()):
        return False
    _last = time.monotonic()
    return True
