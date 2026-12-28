"""Cached Tastytrade OAuth session. The SDK's Session fetches and auto-refreshes its
short-lived access token internally, so construction is cheap and there is no daily
login. Missing/blank creds -> None; the facade treats that as 'Tastytrade unavailable'.

When Tastytrade doesn't answer, this module decides when to log in again, not the callers
(an open dashboard asks many times a second): one attempt at a time for everybody, then a
growing wait (``Wait``). Meanwhile every caller gets ``NotConnected`` at once."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

import httpx
from tastytrade import Session as _SdkSession
from tastytrade.utils import TastytradeError

from app.config import get_settings

logger = logging.getLogger("trading.tastytrade.session")
ET = ZoneInfo("America/New_York")


def _now() -> float:
    return time.monotonic()


def _cap() -> float:
    """The most anyone may wait at this moment, for QQQ's sake: 10 s around its 10:30 entry,
    30 s while it may still enter. Weekdays, so holidays too: their only cost is a few tries
    more, and it needs no calendar, which could itself be failing."""
    now = datetime.now(ET)
    if now.weekday() < 5:
        if clock_time(10, 25) <= now.time() < clock_time(10, 40):
            return 10.0
        if clock_time(9, 15) <= now.time() < clock_time(15, 0):
            return 30.0
    return 300.0


def around_the_entry() -> bool:
    """10:25 to 10:40 ET on a weekday."""
    return _cap() == 10.0


class NotConnected(TastytradeError):
    """Tastytrade didn't answer the last attempt; its message is that attempt's error."""


class Waiting(NotConnected):
    """Nothing was tried: it is too early for the next attempt."""


class Wait:
    """How long to leave Tastytrade alone after failures in a row. The first is tried again at
    once: a single failure is often just that. A login refused twice in a row (a revoked grant, a
    wrong secret) gets the longest wait at any time of day: trying again can't fix it, and
    Tastytrade blocks an address for hours after many of those. One refusal, also after other
    failures, isn't proof yet. New credentials start a new session."""
    STEPS = (0.0, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0)
    LONG, LONG_CAP = 3600.0, 120.0  # an outage this long is asked less often while QQQ may enter
    # Connect needn't sit out a wait, but tries no more often than this.
    PRESS_GAP, PRESS_GAP_REFUSED = 5.0, 60.0

    def __init__(self, what: str, at_the_entry: float = 10.0, least: float = 0.0) -> None:
        """``at_the_entry``: the most to wait around QQQ's 10:30 entry (``_cap``). ``least``: never
        sooner after the last one than this, whoever asks and also when it worked since."""
        self.what, self.at_the_entry, self.least = what, at_the_entry, least
        self.failures = 0           # in a row
        self.refusals = 0           # in a row
        self._since = self._began = -math.inf
        self._pressed = False

    def failed(self, refused: bool = False) -> None:
        self.failures += 1
        self.refusals = self.refusals + 1 if refused else 0
        self._since, self._pressed = _now(), False
        if self.failures == 1:
            self._began = self._since
        if self.failures == 2:
            logger.warning("%s failed twice: waiting between tries from now on, longer each time; "
                           "next one from %s", self.what, self.next_try())

    def ok(self) -> None:
        if self.failures >= 2:
            logger.warning("%s works again after %d failures", self.what, self.failures)
        self.failures, self.refusals, self._pressed = 0, 0, False

    def left(self) -> float:
        """Seconds until the next attempt may start. Worked out anew each time somebody asks,
        so a long wait from the night is cut short at 09:15 and 10:25."""
        if not self.failures:
            return max(0.0, self._since + self.least - _now()) if self.least else 0.0
        wait = self.STEPS[min(self.failures, len(self.STEPS)) - 1]
        if self.refusals >= 2:
            wait = self.STEPS[-1]
        if self._pressed:
            wait = min(wait, self.PRESS_GAP_REFUSED if self.refusals else self.PRESS_GAP)
        if wait > self.at_the_entry and self.refusals < 2:
            cap = _cap()
            if cap == 10.0:
                cap = self.at_the_entry
            if cap == 30.0 and _now() - self._began >= self.LONG:
                cap = self.LONG_CAP
            wait = min(wait, cap)
        return max(0.0, self._since + max(wait, self.least) - _now())

    def next_try(self) -> str:
        return f"{datetime.now(ET) + timedelta(seconds=self.left()):%H:%M:%S} ET"

    def press(self) -> None:
        """The user pressed Connect."""
        self._pressed = True


class Session(_SdkSession):
    """The SDK's session; every request that needs a new login comes through ``refresh``."""
    LOGIN_LIMIT = 15.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.wait = Wait("Tastytrade login")
        self._login: asyncio.Task | None = None
        self._logged_in_at: float | None = None
        self._error = ""
        self.tries = 0                              # attempts that ended, well or not

    def _valid(self) -> bool:
        return time.time() < self.session_expiration - 60       # the SDK's own margin

    def resting(self) -> bool:
        """No login, and too early to try for one: a request would only get NotConnected."""
        return not self._valid() and self.wait.left() > 0

    async def refresh(self, force: bool = False) -> None:
        if not force and self._valid():
            return
        login = self._login
        if login is None or login.done() or login.get_loop() is not asyncio.get_running_loop():
            if self.wait.left() > 0:
                raise Waiting(self._error)
            if self._logged_in_at is not None and _now() - self._logged_in_at < Wait.PRESS_GAP:
                return                              # pressed again: that login is still fresh
            login = self._login = asyncio.create_task(self._log_in(), name="tastytrade-login")
        await asyncio.wait({login})                 # a caller that leaves doesn't end it
        if login.cancelled() or not login.result():
            raise NotConnected(self._error)

    async def _log_in(self) -> bool:
        self._logged_in_at = None
        try:
            async with asyncio.timeout(self.LOGIN_LIMIT):
                await super().refresh(force=True)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the callers get "not connected"
            # "timeout" is the word the status check knows: it asks again soon after one. Usually it
            # is the library's client that gives up first, after 5 s, with an error of its own.
            late = isinstance(exc, TimeoutError | httpx.TimeoutException)
            self._error = "timeout" if late else str(exc) or type(exc).__name__
            if not self.wait.failures:              # one line for an outage, not one for each try
                logger.warning("Tastytrade login failed: %s", " ".join(self._error.split())[:200])
            self.tries += 1
            self.wait.failed(refused="invalid_grant" in self._error or "invalid_client" in self._error)
            return False
        self.tries += 1
        self.wait.ok()
        self._logged_in_at = _now()
        return True


_session: Session | None = None
_lock = asyncio.Lock()


def tt_configured() -> bool:
    s = get_settings()
    return bool(s.tt_provider_secret and s.tt_refresh_token)


async def get_tt_session() -> Session | None:
    global _session
    if not tt_configured():
        return None
    if _session is not None:
        return _session
    async with _lock:
        if _session is None:
            s = get_settings()
            _session = Session(provider_secret=s.tt_provider_secret,
                               refresh_token=s.tt_refresh_token)
        return _session


def allow_one_try() -> None:
    """The user pressed Connect (or saved credentials, or resumed)."""
    if isinstance(_session, Session):
        _session.wait.press()


def reset_tt_session() -> None:
    """Drop the cached session (call after credentials change)."""
    global _session
    _session = None
