"""marketdata/replacing.py: when a chart may have the shared price connection replaced."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app.marketdata import facade, replacing
from app.providers.tastytrade_historical import TastytradeHistoricalProvider
from app.services import trading_calendar
from tests.test_feed_jam import NO_CANDLES, START, fast, feed  # noqa: F401  (fixtures)

DAY, HALF = date(2026, 12, 23), date(2026, 12, 24)          # a regular Wednesday; closes at 13:00


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(replacing, "_last", -replacing.EVERY)


def at(monkeypatch, hms: str, day: date = DAY) -> None:
    now = datetime.combine(day, datetime.strptime(hms, "%H:%M:%S").time(), replacing.ET)
    monkeypatch.setattr(replacing, "_now", lambda: now)


@pytest.mark.parametrize("hms, day, yes", [
    ("00:00:00", DAY, True), ("09:24:59", DAY, True), ("09:25:00", DAY, False), ("10:30:00", DAY, False),
    ("11:30:00", DAY, False), ("16:04:59", DAY, False), ("16:05:00", DAY, True), ("23:59:59", DAY, True),
    ("09:25:00", HALF, False), ("13:04:59", HALF, False), ("13:05:00", HALF, True),
    ("10:30:00", date(2026, 12, 25), True), ("10:30:00", date(2026, 12, 26), True)])
def test_only_when_no_order_can_work(monkeypatch, hms, day, yes):
    at(monkeypatch, hms, day)
    assert replacing.others_may() is yes


def test_a_day_the_calendar_does_not_know_is_a_no(monkeypatch):
    at(monkeypatch, "20:00:00")
    monkeypatch.setattr(trading_calendar, "covered", lambda _day: False)
    assert not replacing.others_may()


def test_once_in_five_minutes_for_all_together(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(replacing.time, "monotonic", lambda: clock[0])
    at(monkeypatch, "11:30:00")
    assert not replacing.others_may()
    at(monkeypatch, "20:00:00")
    assert replacing.others_may() and not replacing.others_may()    # a no doesn't use it up
    clock[0] += 299.0
    assert not replacing.others_may()
    clock[0] += 1.0
    assert replacing.others_may()


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["chart", "backtest prices"])
async def test_a_dead_candle_channel_comes_back_for_others_only_in_the_evening(feed, fast, monkeypatch, who):  # noqa: F811
    f = feed(NO_CANDLES)
    monkeypatch.setattr("app.tastytrade.streamer.get_streamer", lambda: f)

    async def read():
        if who == "chart":
            return await facade.bars("SPY", "1m", START)
        return await TastytradeHistoricalProvider().get_bars("SPY", "1m", START)
    at(monkeypatch, "11:30:00")
    assert await read() == [] and await read() == [] and len(f.made) == 1
    at(monkeypatch, "16:05:00")
    assert len(await read()) == 1 and len(f.made) == 2
    await f.teardown()
