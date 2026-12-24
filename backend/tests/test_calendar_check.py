"""ADR-0027: the morning cross-check against Alpaca's calendar; the earlier close wins."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time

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


def test_a_match_changes_nothing(monkeypatch, sent):
    alpaca(monkeypatch, [{"date": "2026-12-24", "open": "09:30", "close": "13:00"}])
    assert asyncio.run(cc.check_day(HALF)) is None
    assert sent == [] and tc.session_close(HALF).time() == time(13, 0)


def test_alpaca_closing_earlier_wins(monkeypatch, sent):
    alpaca(monkeypatch, [{"date": "2026-12-23", "open": "09:30", "close": "13:00"}])
    assert "using a close at 13:00" in asyncio.run(cc.check_day(DAY))
    assert tc.session_close(DAY).time() == time(13, 0)
    assert tc.is_early_close(DAY) and len(_alerts(sent)) == 1


def test_alpaca_saying_closed_closes_the_day(monkeypatch, sent):
    alpaca(monkeypatch, [])                               # no session listed for that day
    text = asyncio.run(cc.check_day(DAY))
    assert "no session (closed)" in text
    assert not tc.is_trading_day(DAY) and tc.session_close(DAY) is None
    assert "Alpaca" in tc.skip_reason(DAY)
    assert DAY not in tc.sessions(date(2026, 12, 21), date(2026, 12, 31))


def test_alpaca_closing_later_keeps_the_library(monkeypatch, sent):
    alpaca(monkeypatch, [{"date": "2026-12-24", "open": "09:30", "close": "16:00"}])
    text = asyncio.run(cc.check_day(HALF))
    assert "using a close at 13:00" in text and tc.session_close(HALF).time() == time(13, 0)


def test_alpaca_open_on_a_library_holiday_stays_closed(monkeypatch, sent):
    xmas = date(2026, 12, 25)
    alpaca(monkeypatch, [{"date": "2026-12-25", "open": "09:30", "close": "16:00"}])
    assert "no session (closed)" in asyncio.run(cc.check_day(xmas))
    assert not tc.is_trading_day(xmas)


def test_a_failed_read_keeps_the_library_and_never_raises(monkeypatch, sent):
    alpaca(monkeypatch, fail=True)
    assert asyncio.run(cc.check_day(DAY)) is None
    assert sent == [] and tc.session_close(DAY).time() == time(16, 0)


def test_a_later_match_clears_the_override(monkeypatch, sent):
    alpaca(monkeypatch, [])
    asyncio.run(cc.check_day(DAY))
    assert not tc.is_trading_day(DAY)
    alpaca(monkeypatch, [{"date": "2026-12-23", "open": "09:30", "close": "16:00"}])
    assert asyncio.run(cc.check_day(DAY)) is None and tc.is_trading_day(DAY)


def test_the_daily_loop_checks_at_startup_then_at_08(monkeypatch):
    checked, waits = [], []
    clock = [datetime(2026, 12, 23, 6, 0, tzinfo=tc.ET)]

    async def check(d):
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
