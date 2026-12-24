"""XSP on the shared XNYS calendar (user 2026-12-24: trade every trading day, half
days included; ARCHITECT ADR-0027). iron_fly/calendar.py's hand list fails closed
from 2028; on the shared calendar a 2028 session trades, and a half day enters at
09:45, stops trying at 12:30 (close - 30) and settles off the 13:00 close.


"""
from __future__ import annotations

from datetime import date, time

import pytest
import pytest_asyncio

from app.strategies.iron_fly import calendar as cal
from tests.test_iron_fly_sim import ET, FakeFeed, SimClock, _clean, at, entry_fills, flat, make


D2028 = date(2028, 1, 4)          # a regular Tuesday
HALF2028 = date(2028, 11, 24)     # the day after Thanksgiving 2028 (13:00 close)


@pytest_asyncio.fixture(autouse=True)
async def _db():
    from app.db.base import init_db
    await init_db()
    await _clean()
    yield
    await _clean()


@pytest.fixture(autouse=True)
def _settlement_activities(scripted_no_activities):
    return scripted_no_activities


def test_2028_is_a_trading_calendar_year():
    assert cal.is_trading_day(D2028) and cal.skip_reason(D2028) is None
    assert cal.close_time(D2028).time() == time(16, 0)
    assert cal.close_time(HALF2028).time() == time(13, 0)
    assert not cal.is_trading_day(date(2028, 11, 23))          # Thanksgiving


@pytest.mark.asyncio
async def test_a_2028_session_enters_and_settles():
    clock = SimClock(at(D2028, 9, 0))
    s = await make(clock, FakeFeed(clock, flat())).run_session(D2028)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert at(D2028, 9, 45) <= s["entry_time"] <= at(D2028, 9, 46)


@pytest.mark.asyncio
async def test_a_2028_half_day_enters_at_0945_and_settles_off_1300():
    clock = SimClock(at(HALF2028, 9, 0))
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(HALF2028)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert at(HALF2028, 9, 45) <= s["entry_time"] <= at(HALF2028, 9, 46)
    assert s["close_time"].astimezone(ET).time() == time(13, 0)
    assert feed.settle_reads and at(HALF2028, 13, 0) < feed.settle_reads[-1] <= at(HALF2028, 13, 2)


@pytest.mark.asyncio
async def test_a_2028_half_day_data_wait_ends_at_1230():
    clock = SimClock(at(HALF2028, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(HALF2028, 13, 0))
    s = await make(clock, feed).run_session(HALF2028)
    assert s["status"] == "skipped" and "12:30 ET entry cutoff" in s["reason"], s
