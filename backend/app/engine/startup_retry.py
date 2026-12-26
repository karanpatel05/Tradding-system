"""Wait out a passing failure of the account check at startup (ADR-0029 section 4).

One failed request used to make the service an observer for the whole day, for example when
the Mac boots before the network is up. A passing failure (``account_mode.Passing``: no
network, a timeout, a busy Alpaca, a reply that isn't Alpaca's) is now retried in place,
with no time limit, until the check passes or gives a real refusal.

* It never exits by itself: the launcher fetches the newest main at every start.
* Only the network and Alpaca are waited for without limit. Any other passing fault
  (``account_mode.Brief``: a locked database, a crash in the check) is refused after
  ``BRIEF_LIMIT``, so a permanent one still ends with a dashboard that says why.
* One alert after ``ALERT_AFTER``. Nothing answers meanwhile, /health included.
* SIGTERM and SIGINT end the wait at once. During startup uvicorn's own handler only sets a
  flag nothing reads until startup is over, so a restart would hang until macOS killed the
  process.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Awaitable, Callable

from app.broker.account_mode import Brief, Passing

logger = logging.getLogger("trading.startup")

TRY_TIMEOUT = 30.0                      # one whole check, so a hung request can't stall it
WAITS = (5.0, 10.0, 20.0, 40.0, 60.0)   # between tries; then every minute
ALERT_AFTER = 300.0
BRIEF_LIMIT = 180.0                     # a passing fault that isn't the network: then refused
ALERT_TIMEOUT = 10.0


class StartupStopped(RuntimeError):
    """The process was told to stop while it waited: startup must not go on."""


@contextlib.contextmanager
def _stop_on_signal(stop: asyncio.Event):
    """Set ``stop`` on SIGTERM / SIGINT, still calling the handler that was there (uvicorn's,
    which makes the process end by that signal). Off the main thread: no signals to catch."""
    loop = asyncio.get_running_loop()
    before = {}

    def handler(sig, frame):
        loop.call_soon_threadsafe(stop.set)
        if callable(before.get(sig)):
            before[sig](sig, frame)
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            before[sig] = signal.getsignal(sig)
            # A signal that arrived while uvicorn was still importing the app.
            if getattr(getattr(before[sig], "__self__", None), "should_exit", False) is True:
                stop.set()
            signal.signal(sig, handler)
    except ValueError:                  # not the main thread (tests)
        before.clear()
    try:
        yield
    finally:
        for sig, old in before.items():
            signal.signal(sig, old if old is not None else signal.SIG_DFL)


async def _alert(waited: float, reason: str) -> None:
    from app.services.alerts import send_alert
    try:
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"The trader has been waiting {waited / 60:.0f} minutes to "
            f"start: {reason}. It keeps retrying and starts by itself. Until then nothing "
            f"trades and the dashboard doesn't answer."), timeout=ALERT_TIMEOUT)
    except Exception:  # noqa: BLE001 - an alert must never stop the retry
        logger.exception("Startup wait alert failed")


async def _retry(check: Callable[[], Awaitable[str | None]]) -> str | None:
    started, tries, alerted = time.monotonic(), 0, False
    brief_since: float | None = None
    while True:
        try:
            why = await asyncio.wait_for(check(), timeout=TRY_TIMEOUT)
        except TimeoutError:
            why = Passing(f"the account check got no answer in {TRY_TIMEOUT:.0f} s")
        waited = time.monotonic() - started
        if not isinstance(why, Brief):
            brief_since = None
        elif brief_since is None:
            brief_since = waited
        elif waited - brief_since >= BRIEF_LIMIT:
            why = f"{why}; still so after {(waited - brief_since) / 60:.0f} minutes of retries"
        if not isinstance(why, Passing):
            if tries:
                logger.warning("Startup check %s after %d retries (%.0f s)",
                               "passed" if why is None else "refused", tries, waited)
            return why
        pause = WAITS[min(tries, len(WAITS) - 1)]
        tries += 1
        logger.warning("Startup is waiting: %s; try %d in %.0f s", why, tries + 1, pause)
        if not alerted and waited >= ALERT_AFTER:
            alerted = True
            await _alert(waited, why)
        await asyncio.sleep(pause)


async def wait_for_check(check: Callable[[], Awaitable[str | None]]) -> str | None:
    """None when the check passed, else its refusal. Raises StartupStopped when told to stop."""
    stop = asyncio.Event()
    with _stop_on_signal(stop):
        work, stopping = asyncio.ensure_future(_retry(check)), asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({work, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                logger.warning("Told to stop while waiting to start")
                raise StartupStopped("stopped while waiting to start")
            return work.result()
        finally:
            for task in (work, stopping):
                task.cancel()
            await asyncio.wait({work, stopping}, timeout=2.0)
