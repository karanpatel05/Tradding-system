"""Cached Tastytrade OAuth session. The SDK's Session fetches and auto-refreshes its
short-lived access token internally, so construction is cheap and there is no daily
login. Missing/blank creds -> None; the facade treats that as 'Tastytrade unavailable'.

When Tastytrade doesn't answer, this module decides when to log in again, not the callers
(an open dashboard asks many times a second): one attempt at a time for everybody, then a
growing wait (``Wait``). Meanwhile every caller gets ``NotConnected`` at once."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

from tastytrade import Session as _SdkSession
from tastytrade.utils import TastytradeError

from app.config import get_settings

logger = logging.getLogger("trading.tastytrade.session")
ET = ZoneInfo("America/New_York")


def _now() -> float:
    return time.monotonic()


def _entry_hours() -> bool:
    """Weekdays 09:15-15:00 ET, while QQQ may still enter. Holidays count too: the only cost
    is a shorter wait, and it needs no calendar, which could itself be failing."""
    now = datetime.now(ET)
    return now.weekday() < 5 and clock_time(9, 15) <= now.time() < clock_time(15, 0)


class NotConnected(TastytradeError):
    """Tastytrade didn't answer the last attempt; its message is that attempt's error."""


class Wait:
    """How long to leave Tastytrade alone after failures in a row."""
    STEPS = (5.0, 15.0, 60.0, 300.0)
    ENTRY_HOURS_MAX = 30.0          # prices must be back soon while QQQ may still enter
    PRESS_GAP = 5.0                 # Connect tries at once, but not more often than this

    def __init__(self) -> None:
        self.failures = 0           # in a row
        self._since = 0.0
        self._pressed = False

    def failed(self) -> None:
        self.failures += 1
        self._since, self._pressed = _now(), False

    def ok(self) -> None:
        self.failures, self._pressed = 0, False

    def left(self) -> float:
        """Seconds until the next attempt may start. Worked out anew each time, so a long wait
        from the night becomes a short one at 09:15."""
        if not self.failures:
            return 0.0
        wait = self.STEPS[min(self.failures, len(self.STEPS)) - 1]
        if self._pressed:
            wait = self.PRESS_GAP
        elif wait > self.ENTRY_HOURS_MAX and _entry_hours():
            wait = self.ENTRY_HOURS_MAX
        return max(0.0, self._since + wait - _now())

    def press(self) -> None:
        """The user pressed Connect: the next attempt needn't sit out a long wait."""
        self._pressed = True


class Session(_SdkSession):
    """The SDK's session; every request that needs a new login comes through ``refresh``."""
    LOGIN_LIMIT = 15.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.wait = Wait()
        self._login: asyncio.Task | None = None
        self._logged_in_at: float | None = None
        self._error = ""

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
                raise NotConnected(self._error)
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
            self._error = str(exc) or type(exc).__name__
            self.wait.failed()
            at = datetime.now(ET) + timedelta(seconds=self.wait.left())
            logger.warning("Tastytrade login failed (%d in a row), next try from %s ET: %s",
                           self.wait.failures, f"{at:%H:%M:%S}", " ".join(self._error.split())[:200])
            return False
        if self.wait.failures:
            logger.warning("Tastytrade login works again after %d failures", self.wait.failures)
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
