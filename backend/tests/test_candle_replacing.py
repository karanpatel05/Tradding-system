"""marketdata/replacing.py: when a chart may have the shared price connection replaced."""
from __future__ import annotations

from datetime import date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.db.base import init_db, session_scope
from app.db.models import IronFlySession, QqqSpreadSession
from app.marketdata import facade, replacing
from tests.test_feed_jam import NO_CANDLES, START, fast, feed  # noqa: F401  (fixtures)

DAY = date(2026, 12, 23)                                    # a Wednesday, regular hours


@pytest_asyncio.fixture(autouse=True)
async def clean(monkeypatch):
    await init_db()

    async def empty():
        async with session_scope() as s:
            for model in (QqqSpreadSession, IronFlySession):
                await s.execute(delete(model).where(model.session_date.in_((DAY, date(2026, 12, 24)))))
    await empty()
    monkeypatch.setattr(replacing, "_last", -replacing.EVERY)
    yield
    await empty()


def at(monkeypatch, hms: str, day: date = DAY) -> None:
    now = datetime.combine(day, datetime.strptime(hms, "%H:%M:%S").time(), replacing.ET)
    monkeypatch.setattr(replacing, "_now", lambda: now)


async def qqq(status: str, key="qqq_credit_spread", **data) -> None:
    async with session_scope() as s:
        s.add(QqqSpreadSession(strategy_key=key, session_date=DAY, status=status, data=data))




@pytest.mark.asyncio
@pytest.mark.parametrize("hms, day, yes", [
    ("09:20:00", DAY, True), ("10:24:59", DAY, True), ("10:25:00", DAY, False), ("10:39:59", DAY, False),
    ("10:40:00", DAY, True), ("15:39:59", DAY, True), ("15:40:00", DAY, False), ("16:04:59", DAY, False),
    ("16:05:00", DAY, True), ("12:39:59", date(2026, 12, 24), True), ("12:40:00", date(2026, 12, 24), False),
    ("13:04:59", date(2026, 12, 24), False), ("13:05:00", date(2026, 12, 24), True),
    ("10:30:00", date(2026, 12, 25), True), ("10:30:00", date(2026, 12, 26), True)])
async def test_the_times(monkeypatch, hms, day, yes):
    at(monkeypatch, hms, day)
    assert await replacing.others_may() is yes


@pytest.mark.asyncio
@pytest.mark.parametrize("status, data, yes", [
    ("open", {}, True), ("skipped", {}, True), ("expiry_pending", {}, True), ("settled", {}, True),
    ("pending", {}, False), ("entering", {}, False), ("closing", {}, False), ("error", {}, False),
    ("open", {"entry_working": 1}, False), ("open", {"unsettled": [{"ref": "x"}]}, False)])
async def test_a_held_spread_does_not_forbid_it_one_that_may_have_an_order_does(monkeypatch, status, data, yes):
    at(monkeypatch, "11:30:00")
    await qqq("open")                                       # main, held
    await qqq(status, key="qqq_other", **data)              # any other spread of that day
    assert await replacing.others_may() is yes


@pytest.mark.asyncio
@pytest.mark.parametrize("status, yes", [("waiting", False), ("entering", False), ("open", False),
                                         ("settled", True), ("closed", True), ("skipped", True)])
async def test_the_fly_must_hold_nothing(monkeypatch, status, yes):
    at(monkeypatch, "11:30:00")
    async with session_scope() as s:
        s.add(IronFlySession(strategy_key="xsp_iron_fly", session_date=DAY, status=status))
    assert await replacing.others_may() is yes


@pytest.mark.asyncio
async def test_once_in_five_minutes_for_all_and_never_when_it_cannot_be_read(monkeypatch):
    at(monkeypatch, "11:30:00")
    clock = [1000.0]
    monkeypatch.setattr(replacing.time, "monotonic", lambda: clock[0])
    assert await replacing.others_may() and not await replacing.others_may()
    clock[0] += 299.0
    assert not await replacing.others_may()
    clock[0] += 1.0

    async def locked(_day):
        raise OSError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(replacing, "_nobody_needs_prices", locked)
        assert not await replacing.others_may()
    assert await replacing.others_may()                     # a no doesn't use the five minutes up


@pytest.mark.asyncio
async def test_a_chart_with_a_dead_candle_channel_gets_its_bars_back(feed, fast, monkeypatch):  # noqa: F811
    """With a QQQ spread held at 11:30; not while an order works."""
    at(monkeypatch, "11:30:00")
    f = feed(NO_CANDLES)
    await qqq("entering")
    assert await facade.bars("SPY", "1m", START) == [] and len(f.made) == 1
    async with session_scope() as s:
        await s.execute(delete(QqqSpreadSession).where(QqqSpreadSession.session_date == DAY))
    await qqq("open")
    assert len(await facade.bars("SPY", "1m", START)) == 1 and len(f.made) == 2
    await f.teardown()
