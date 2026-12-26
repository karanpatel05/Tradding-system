"""Is the live service's restart window open? For scripts/release_live.sh (ADR-0030, ADR-0007).

The window is CLOSED from 09:30 ET until the session close + 65 minutes on a trading day
(17:05 normally, 14:05 on a 13:00 half day). This command starts nothing from 09:15 either,
since a restart can take minutes and must not still be running at the open. It is open
otherwise: before 09:15, after the close + 65 minutes,
and all day on weekends and exchange holidays. Nothing is started from 09:40 to 09:50 ET,
not even an explicit rollback, so a restart (which can take minutes, with a UI build) can't
run into the 09:45-09:50 XSP entry.

The day's close comes from the app's own calendar module (app.services.trading_calendar)
in the given backend folder, and the time from this machine's clock. It never asks the
running app, because a broken version may not answer. If the calendar can't be read, the
strict rule applies: every weekday is treated as a full trading day (closed 09:30-17:05).

There is deliberately no way to set the time or the close from outside (no option, no
environment variable): only the tests call ``decide`` with their own values.

    python release_window.py <live backend folder>

prints one line and exits 0 = open, 1 = closed, 2 = the 09:40-09:50 no-touch minutes.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OPEN = time(9, 30)
START_MARGIN = timedelta(minutes=15)   # a restart (up to minutes, with a UI build) begun at
                                       # 09:29 would still run at the open: closed from 09:15
STRICT_CLOSE = time(16, 0)        # the strict rule's close: 16:00 + 65 min = 17:05
AFTER_CLOSE = timedelta(minutes=65)
NO_TOUCH = (time(9, 40), time(9, 50))   # 09:45-09:50 is the XSP entry; 5 min of margin

OPEN_, CLOSED, NO_TOUCH_ = "open", "closed", "no_touch"
EXIT = {OPEN_: 0, CLOSED: 1, NO_TOUCH_: 2}


def decide(now: datetime, close: datetime | None) -> tuple[str, str]:
    """``now``: an aware time. ``close``: that ET day's session close (aware), or None
    when the day doesn't trade. Returns (state, words)."""
    now = now.astimezone(ET)
    if close is None:
        return OPEN_, "not a trading day: the window is open"
    close = close.astimezone(ET)
    start = datetime.combine(now.date(), OPEN, ET) - START_MARGIN
    end = close + AFTER_CLOSE
    if datetime.combine(now.date(), NO_TOUCH[0], ET) <= now < datetime.combine(
            now.date(), NO_TOUCH[1], ET):
        return NO_TOUCH_, "09:40-09:50 ET: nothing is started (the 09:45-09:50 XSP entry)"
    if start <= now < end:
        return CLOSED, f"closed until {end:%H:%M} ET (close {close:%H:%M} + 65 min)"
    return OPEN_, f"open (today's window was {start:%H:%M}-{end:%H:%M} ET)"


def strict_close(d: date) -> datetime | None:
    """The fallback when the calendar can't be read: every weekday trades to 16:00."""
    return None if d.weekday() >= 5 else datetime.combine(d, STRICT_CLOSE, ET)


def calendar_close(backend: str, d: date) -> datetime | None:
    sys.path.insert(0, backend)
    from app.services import trading_calendar as tc   # the released code's own calendar
    # A failed build would raise the app's calendar_build_failed alert from here: never
    # from this check (it isn't the app, and the app alerts on its own).
    tc._alert = lambda kind, message: None
    # The calendar "fails closed" for trading (no build, or a day out of range = not a
    # trading day). For restarts that would OPEN the window, so treat it as unreadable.
    if not tc.covered(d):
        raise LookupError(f"{d} is outside the calendar's range")
    return tc.session_close(d)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release_window.py <live backend folder>", file=sys.stderr)
        return 1                                  # unusable: treat as closed
    now = datetime.now(ET)
    note = ""
    try:
        close = calendar_close(argv[1], now.date())
    except Exception as exc:  # noqa: BLE001 - any failure means the strict rule
        close = strict_close(now.date())
        note = f" [calendar unreadable ({type(exc).__name__}): strict 17:05 rule]"
    state, words = decide(now, close)
    print(f"{state}: {words}{note}")
    return EXIT[state]


if __name__ == "__main__":
    sys.exit(main(sys.argv))
