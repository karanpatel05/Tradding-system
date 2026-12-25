"""ADR-0027: the morning cross-check against Alpaca's calendar; the earlier close wins."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta

import pytest

from app.services import calendar_check as cc
from app.services import trading_calendar as tc

DAY = date(2026, 12, 23)          # a regular session in the library
HALF = date(2026, 12, 24)         # a 13:00 half day


@pytest.fixture(autouse=True)
def clean():
    tc._alpaca.clear()
    yield
    tc._alpaca.clear()


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def alert(kind, message, data=None):
        out.append((kind, message, data))

    async def journal(message, **kw):
        out.append(("journal", message, kw.get("data")))
    from app.services import alerts, journal as journal_mod
    monkeypatch.setattr(alerts, "send_alert", alert)
    monkeypatch.setattr(journal_mod, "log_event", journal)
    return out


def alpaca(monkeypatch, rows=None, fail=False):
    from app.broker import alpaca_client as ac
    monkeypatch.setattr(ac, "configured", lambda: True)

    async def request(method, path, *, params=None, **kw):
        assert method == "GET" and path == "/v2/calendar"
        if fail:
            raise RuntimeError("down")
        return rows
    monkeypatch.setattr(ac, "request", request)


def _alerts(sent):
    return [m for k, m, _ in sent if k == "calendar_mismatch"]


PRE_OPEN = datetime(2026, 12, 23, 8, 0, tzinfo=tc.ET)          # the 08:00 check


def library_rows(d, change=None):
    """Alpaca rows for d-7..d+7 matching the library, with ``change``
    {day: (open, close) or None (no row)} applied."""
    from datetime import timedelta
    rows = {}
    x = d - cc.WINDOW
    while x <= d + cc.WINDOW:                     # the library alone, never an override
        if tc.library_close(x) is not None:
            rows[x] = (tc.library_open(x).strftime("%H:%M"),
                       tc.library_close(x).strftime("%H:%M"))
        x += timedelta(days=1)
    for x, v in (change or {}).items():
        if v is None:
            rows.pop(x, None)
        else:
            rows[x] = v
    return [{"date": x.isoformat(), "open": o, "close": c} for x, (o, c) in sorted(rows.items())]


def test_a_match_changes_nothing(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(HALF))
    assert asyncio.run(cc.check_day(HALF, PRE_OPEN)) is None
    assert sent == [] and tc.session_close(HALF).time() == time(13, 0)


def test_alpaca_closing_earlier_wins(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(DAY, {DAY: ("09:30", "13:00")}))
    assert "using a close at 13:00" in asyncio.run(cc.check_day(DAY, PRE_OPEN))
    assert tc.session_close(DAY).time() == time(13, 0)
    assert tc.is_early_close(DAY) and len(_alerts(sent)) == 1


def test_alpaca_saying_closed_closes_the_day(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(DAY, {DAY: None}))   # the window lists every other day
    text = asyncio.run(cc.check_day(DAY, PRE_OPEN))
    assert "no session (closed)" in text
    assert not tc.is_trading_day(DAY) and tc.session_close(DAY) is None
    assert "Alpaca" in tc.skip_reason(DAY)
    assert DAY not in tc.sessions(date(2026, 12, 21), date(2026, 12, 31))


def test_alpaca_closing_later_keeps_the_library(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(HALF, {HALF: ("09:30", "16:00")}))
    text = asyncio.run(cc.check_day(HALF, PRE_OPEN))
    assert "using a close at 13:00" in text and tc.session_close(HALF).time() == time(13, 0)


def test_alpaca_open_on_a_library_holiday_stays_closed(monkeypatch, sent):
    xmas = date(2026, 12, 25)
    alpaca(monkeypatch, library_rows(xmas, {xmas: ("09:30", "16:00")}))
    assert "no session (closed)" in asyncio.run(cc.check_day(xmas, PRE_OPEN))
    assert not tc.is_trading_day(xmas)


def test_a_failed_read_keeps_the_library_and_never_raises(monkeypatch, sent):
    alpaca(monkeypatch, fail=True)
    assert asyncio.run(cc.check_day(DAY, PRE_OPEN)) == cc.READ_FAILED
    assert sent == [] and tc.session_close(DAY).time() == time(16, 0)


@pytest.mark.parametrize("reply", [
    None,                                                   # a 204 / empty body
    [],                                                     # an empty list
    {"date": "2026-12-23"},                                 # not a list
    [{"date": "2026-12-22", "open": "09:30", "close": "16:00"}],   # too short a window
    "rows",
])
def test_an_empty_short_or_malformed_reply_is_a_failed_read_not_closed(monkeypatch, sent, reply):
    """CODE REVIEWER #234 blocker: never read an unbelievable answer as "closed"."""
    alpaca(monkeypatch, reply)
    assert asyncio.run(cc.check_day(DAY, PRE_OPEN)) == cc.READ_FAILED
    assert tc.is_trading_day(DAY) and sent == []


def test_a_reformatted_date_still_parses(monkeypatch, sent):
    rows = [{**r, "date": r["date"] + "T00:00:00Z"} for r in library_rows(DAY)]
    alpaca(monkeypatch, rows)
    assert asyncio.run(cc.check_day(DAY, PRE_OPEN)) is None and tc.is_trading_day(DAY)


def test_an_unparseable_row_is_a_failed_read(monkeypatch, sent):
    rows = library_rows(DAY)
    rows[0] = {**rows[0], "close": "late"}
    alpaca(monkeypatch, rows)
    assert asyncio.run(cc.check_day(DAY, PRE_OPEN)) == cc.READ_FAILED and tc.is_trading_day(DAY)


def test_closed_is_never_applied_after_the_open(monkeypatch, sent):
    """CODE REVIEWER #234 1b: a mid-day restart must not close a session that holds a
    position (QQQ's plan() would go None and skip its expiry booking): alert only."""
    alpaca(monkeypatch, library_rows(DAY, {DAY: None}))
    text = asyncio.run(cc.check_day(DAY, datetime(2026, 12, 23, 11, 0, tzinfo=tc.ET)))
    assert "NOT closing a session that has already opened" in text
    assert tc.is_trading_day(DAY) and tc.session_close(DAY).time() == time(16, 0)
    assert len(_alerts(sent)) == 1


def test_an_earlier_close_still_applies_after_the_open(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(DAY, {DAY: ("09:30", "14:00")}))
    asyncio.run(cc.check_day(DAY, datetime(2026, 12, 23, 11, 0, tzinfo=tc.ET)))
    assert tc.session_close(DAY).time() == time(14, 0)


def test_a_different_open_is_reported_not_applied(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(DAY, {DAY: ("10:30", "16:00")}))
    text = asyncio.run(cc.check_day(DAY, PRE_OPEN))
    assert "10:30-16:00" in text and tc.session_open(DAY).time() == time(9, 30)


def test_a_later_match_clears_the_override(monkeypatch, sent):
    alpaca(monkeypatch, library_rows(DAY, {DAY: None}))
    asyncio.run(cc.check_day(DAY, PRE_OPEN))
    assert not tc.is_trading_day(DAY)
    alpaca(monkeypatch, library_rows(DAY))
    assert asyncio.run(cc.check_day(DAY, PRE_OPEN)) is None and tc.is_trading_day(DAY)


def test_the_daily_loop_checks_at_startup_then_at_08(monkeypatch):
    checked, waits = [], []
    clock = [datetime(2026, 12, 23, 6, 0, tzinfo=tc.ET)]

    async def check(d, now=None):
        checked.append(d)

    async def sleep(seconds):
        waits.append(seconds)
        clock[0] = datetime(2026, 12, 24, 8, 0, tzinfo=tc.ET)
        if len(waits) > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(cc, "check_day", check)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cc.run_daily(now_fn=lambda: clock[0], sleep=sleep))
    assert checked == [date(2026, 12, 23), date(2026, 12, 24)]
    assert waits[0] == 2 * 3600                             # 06:00 -> 08:00


def test_the_check_is_wired_into_the_trader_services():
    from pathlib import Path
    import app.main as main
    assert "calendar-cross-check" in Path(main.__file__).read_text()



def test_an_early_wake_checks_the_day_once(monkeypatch):
    checked, waits = [], []
    clock = [datetime(2026, 12, 23, 8, 0, tzinfo=tc.ET)]

    async def check(d, now=None):
        checked.append(d)

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) > 2:
            raise asyncio.CancelledError
        # wake a second early, still the same day
    monkeypatch.setattr(cc, "check_day", check)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cc.run_daily(now_fn=lambda: clock[0], sleep=sleep))
    assert checked == [date(2026, 12, 23)]


def test_a_failed_read_is_retried_then_alerted_once(monkeypatch, sent):
    calls, waits = [], []
    clock = [datetime(2026, 12, 23, 8, 0, tzinfo=tc.ET)]

    async def check(d, now=None):
        calls.append(d)
        return cc.READ_FAILED

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) > cc.RETRIES:
            raise asyncio.CancelledError
    monkeypatch.setattr(cc, "check_day", check)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cc.run_daily(now_fn=lambda: clock[0], sleep=sleep))
    assert len(calls) == cc.RETRIES + 1
    assert waits[:cc.RETRIES] == [60.0, 120.0, 240.0, 480.0, 960.0]
    assert [k for k, _, _ in sent] == ["calendar_check_failed"]


# --- the shared calendar itself is down at 08:00 (found by XSP, 12-25) ---

@pytest.fixture
def calendar_down(monkeypatch):
    """No good build of the shared calendar until ``up()``: every day is uncovered."""
    tc._reset()
    real, state = tc._build, {"up": False}

    def build(day):
        if not state["up"]:
            raise OSError("calendar down")
        return real(day)
    monkeypatch.setattr(tc, "_build", build)
    monkeypatch.setattr(tc, "_alert", lambda kind, message: None)

    def up():
        state["up"] = True
        tc._retry_at = None                                 # its backoff has elapsed
    yield up
    tc._reset()


def test_a_calendar_down_at_08_is_checked_once_it_recovers(monkeypatch, sent, calendar_down):
    """The library has no build at 08:00 and recovers at 08:05: the cross-check still
    runs that day and applies Alpaca's unscheduled 13:00 close."""
    rows = [{"date": f"2026-12-{x}", "open": "09:30", "close": "16:00"}
            for x in (16, 17, 18, 21, 22, 23, 28, 29, 30)]
    rows += [{"date": "2026-12-24", "open": "09:30", "close": "13:00"}]
    rows[5]["close"] = "13:00"                              # DAY closes early at Alpaca
    alpaca(monkeypatch, rows)
    clock = [datetime(2026, 12, 23, 8, 0, tzinfo=tc.ET)]

    async def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)
        if clock[0] >= datetime(2026, 12, 23, 8, 5, tzinfo=tc.ET):
            calendar_down()
        if clock[0].date() != DAY:
            raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cc.run_daily(now_fn=lambda: clock[0], sleep=sleep))
    assert tc.session_close(DAY).time() == time(13, 0)
    assert len(_alerts(sent)) == 1
    assert not [k for k, _, _ in sent if k == "calendar_check_failed"]


def test_a_calendar_that_stays_down_is_alerted_once_and_says_so(monkeypatch, sent,
                                                                calendar_down):
    alpaca(monkeypatch, [])                                 # never reached
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) > cc.RETRIES:
            raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cc.run_daily(now_fn=lambda: PRE_OPEN, sleep=sleep))
    assert waits[:cc.RETRIES] == [60.0, 120.0, 240.0, 480.0, 960.0]
    assert [k for k, _, _ in sent] == ["calendar_check_failed"]
    assert "shared trading calendar is unavailable" in sent[0][1]
