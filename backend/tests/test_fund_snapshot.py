"""Fund allocation: the daily snapshot, get-or-create and the 09:30 task."""
import asyncio
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import FundSnapshot
from app.services import fund_allocation as fa
from app.services import market

SPY, XSP, QQQ = "spy_iron_fly", "xsp_iron_fly", "qqq_credit_spread"
ET = market.ET
DAY = date(2026, 12, 2)  # a Wednesday
TOMORROW = DAY + timedelta(days=1)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/snap.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(market, "regular_session_close",
                        lambda d: datetime.combine(d, market.REGULAR_CLOSE, ET))
    asyncio.run(init_db())
    yield
    asyncio.run(engine.dispose())


async def _rows() -> int:
    async with session_scope() as s:
        return (await s.execute(select(func.count()).select_from(FundSnapshot))).scalar_one()


def _equity(monkeypatch, *values):
    calls = []
    seq = list(values)

    async def read():
        calls.append(1)
        return seq.pop(0) if len(seq) > 1 else seq[0]
    monkeypatch.setattr(fa, "read_equity", read)
    return calls


def test_snapshot_created_once(db, monkeypatch):
    calls = _equity(monkeypatch, 100000.0)

    async def go():
        a = await fa.snapshot_for(DAY)
        b = await fa.snapshot_for(DAY)
        return a, b
    a, b = asyncio.run(go())
    # Nothing saved: thirds (SPY 33.33, QQQ 33.33, XSP 33.34).
    assert a["allocations"][SPY]["fund"] == 33330.0 and a["allocations"][SPY]["position"] == 6
    assert a["allocations"][QQQ]["fund"] == 33330.0 and a["allocations"][QQQ]["position"] == 33
    assert a["allocations"][XSP]["fund"] == 33340.0 and a["allocations"][XSP]["position"] == 6
    assert a["source"] == "on_demand"
    assert b["taken_at"] == a["taken_at"] and len(calls) == 1


def test_concurrent_get_or_create_one_row(db, monkeypatch):
    reads = []

    async def read():
        n = len(reads)
        reads.append(n)
        if n == 1:
            await asyncio.sleep(0.2)
            return 90000.0
        return 100000.0
    monkeypatch.setattr(fa, "read_equity", read)

    async def go():
        a, b = await asyncio.gather(fa.snapshot_for(DAY), fa.snapshot_for(DAY))
        return a, b, await _rows()
    a, b, rows = asyncio.run(go())
    assert rows == 1
    assert a["equity"] == b["equity"] == 100000.0


def test_allocation_change_after_snapshot_keeps_today(db, monkeypatch):
    _equity(monkeypatch, 100000.0)

    async def go():
        first = await fa.snapshot_for(DAY)
        await fa.save_percents({SPY: 80, XSP: 0, QQQ: 20})
        again = await fa.snapshot_for(DAY)
        nxt = await fa.snapshot_for(TOMORROW)
        return first, again, nxt
    first, again, nxt = asyncio.run(go())
    assert again == first
    assert first["allocations"][SPY]["percent"] == 33.33
    assert nxt["allocations"][SPY]["percent"] == 80.0
    assert nxt["allocations"][SPY]["fund"] == 80000.0


def test_equity_unavailable_writes_nothing(db, monkeypatch):
    _equity(monkeypatch, None)

    async def go():
        return await fa.snapshot_for(DAY), await _rows()
    snap, rows = asyncio.run(go())
    assert snap is None and rows == 0


@pytest.mark.parametrize("bal", [{}, {"net_liquidation": 0}, {"net_liquidation": None},
                                 {"net_liquidation": -5.0}, {"net_liquidation": "x"},
                                 {"net_liquidation": float("nan")}])
def test_read_equity_unavailable(monkeypatch, bal):
    async def balances():
        return bal
    monkeypatch.setattr("app.broker.account.balances", balances)
    assert asyncio.run(fa.read_equity()) is None


def test_read_equity_ok_and_exception(monkeypatch):
    async def ok():
        return {"net_liquidation": 123456.78}

    async def boom():
        raise RuntimeError("down")
    monkeypatch.setattr("app.broker.account.balances", ok)
    assert asyncio.run(fa.read_equity()) == 123456.78
    monkeypatch.setattr("app.broker.account.balances", boom)
    assert asyncio.run(fa.read_equity()) is None


def test_holiday_no_snapshot(db, monkeypatch):
    monkeypatch.setattr(market, "regular_session_close", lambda d: None)
    calls = _equity(monkeypatch, 100000.0)

    async def go():
        return await fa.snapshot_for(DAY), await _rows()
    snap, rows = asyncio.run(go())
    assert snap is None and rows == 0 and calls == []


def test_today_snapshot_is_read_only(db, monkeypatch):
    calls = _equity(monkeypatch, 100000.0)

    async def go():
        before = await fa.today_snapshot(DAY)
        rows = await _rows()
        await fa.snapshot_for(DAY)
        return before, rows, await fa.today_snapshot(DAY)
    before, rows, after = asyncio.run(go())
    assert before is None and rows == 0 and len(calls) == 1
    assert after is not None and after["equity"] == 100000.0


def test_fund_sizing_for_key(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    s = asyncio.run(fa.fund_sizing(SPY, DAY))
    assert s == fa.FundSizing(snapshot_date=DAY, equity=100000.0, percent=33.33,
                              fund=33330.0, position=6, unit="fly", per_unit=5000.0)
    x = asyncio.run(fa.fund_sizing(XSP, DAY))          # same day: the same snapshot
    assert x == fa.FundSizing(snapshot_date=DAY, equity=100000.0, percent=33.34,
                              fund=33340.0, position=6, unit="fly", per_unit=5000.0)
    _equity(monkeypatch, None)
    assert asyncio.run(fa.fund_sizing(SPY, TOMORROW)) is None


def test_scheduler_takes_at_0930_and_retries(db, monkeypatch):
    clock = {"now": datetime(2026, 12, 2, 9, 0, tzinfo=ET)}
    calls = _equity(monkeypatch, None, 100000.0)
    seen = []

    async def sleep(seconds):
        rows = await _rows()
        if clock["now"] < datetime(2026, 12, 2, 9, 30, tzinfo=ET):
            assert rows == 0
        seen.append((clock["now"], rows))
        if clock["now"].date() > DAY:
            raise asyncio.CancelledError
        clock["now"] += timedelta(seconds=seconds)

    async def go():
        with pytest.raises(asyncio.CancelledError):
            await fa.run_snapshot_scheduler(now_fn=lambda: clock["now"], sleep=sleep)
        async with session_scope() as s:
            return (await s.execute(select(FundSnapshot))).scalars().all()
    rows = asyncio.run(go())
    assert len(calls) == 2 and len(rows) == 1
    assert rows[0].source == "scheduled" and rows[0].session_date == DAY
    assert seen[0][0] == datetime(2026, 12, 2, 9, 0, tzinfo=ET)
