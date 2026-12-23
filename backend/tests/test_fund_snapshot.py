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

# XSP is archived: the listed strategies are XSP and QQQ.
XSP, QQQ = "xsp_iron_fly", "qqq_credit_spread"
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
    assert a["allocations"][XSP]["fund"] == 50000.0 and a["allocations"][XSP]["position"] == 16
    assert a["allocations"][QQQ]["fund"] == 50000.0 and a["allocations"][QQQ]["position"] == 50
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
        await fa.save_percents({XSP: 80, QQQ: 20})
        again = await fa.snapshot_for(DAY)
        nxt = await fa.snapshot_for(TOMORROW)
        return first, again, nxt
    first, again, nxt = asyncio.run(go())
    assert again == first
    assert first["allocations"][XSP]["percent"] == 50.0
    assert nxt["allocations"][XSP]["percent"] == 80.0
    assert nxt["allocations"][XSP]["fund"] == 80000.0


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
    s = asyncio.run(fa.fund_sizing(XSP, DAY))
    assert s == fa.FundSizing(snapshot_date=DAY, equity=100000.0, percent=50.0,
                              fund=50000.0, position=16, unit="fly", per_unit=3000.0)
    _equity(monkeypatch, None)
    assert asyncio.run(fa.fund_sizing(XSP, TOMORROW)) is None


def test_small_fund_sizes_one_capped_and_journaled_once(db, monkeypatch):
    """Minimum rule through the live path: fund_sizing gives 1 below the unit, the live
    cap still applies, and the snapshot journals the reason once per strategy."""
    from app.broker import account_mode
    from app.services import journal
    _equity(monkeypatch, 1600.0)                       # $800 each at the default 50/50
    lines = []

    async def log_event(message, **kw):
        lines.append((kw.get("strategy_key"), message))
    monkeypatch.setattr(journal, "log_event", log_event)
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: None)
    q = asyncio.run(fa.fund_sizing(QQQ, DAY))
    assert q.fund == 800.0 and q.position == 1
    assert asyncio.run(fa.fund_sizing(XSP, DAY)).position == 1
    assert sorted(lines) == [
        (QQQ, "Fund $800.00 below the $1,000 unit: sizing 1 spread by the minimum rule"),
        (XSP, "Fund $800.00 below the $3,000 unit: sizing 1 fly by the minimum rule")]
    # A cap of 0 still wins over the minimum rule.
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: 0)
    assert asyncio.run(fa.fund_sizing(QQQ, DAY)).position == 0
    assert len(lines) == 2                             # the existing snapshot is reused


def test_two_and_a_half_units_size_two_then_the_cap(db, monkeypatch):
    from app.broker import account_mode
    _equity(monkeypatch, 5000.0)                       # $2,500 each: 2.5 QQQ units
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: None)
    assert asyncio.run(fa.fund_sizing(QQQ, DAY)).position == 2
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: 1)
    assert asyncio.run(fa.fund_sizing(QQQ, DAY)).position == 1


def test_only_the_strategy_below_its_unit_is_journaled(db, monkeypatch):
    """$2,500 each: QQQ sizes 2 by floor (no line), XSP sizes 1 by the minimum rule."""
    from app.broker import account_mode
    from app.services import journal
    _equity(monkeypatch, 5000.0)
    lines = []

    async def log_event(message, **kw):
        lines.append((kw.get("strategy_key"), message))
    monkeypatch.setattr(journal, "log_event", log_event)
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: None)
    assert asyncio.run(fa.fund_sizing(QQQ, DAY)).position == 2
    assert asyncio.run(fa.fund_sizing(XSP, DAY)).position == 1
    assert lines == [
        (XSP, "Fund $2,500.00 below the $3,000 unit: sizing 1 fly by the minimum rule")]


def test_xsp_9000_sizes_three_then_the_cap(db, monkeypatch):
    from app.broker import account_mode
    _equity(monkeypatch, 18000.0)                      # $9,000 each: 3 XSP units
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: None)
    assert asyncio.run(fa.fund_sizing(XSP, DAY)).position == 3
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key: 1)
    assert asyncio.run(fa.fund_sizing(XSP, DAY)).position == 1


def test_no_snapshot_still_skips(db, monkeypatch):
    _equity(monkeypatch, None)                         # equity unavailable: no snapshot
    assert asyncio.run(fa.fund_sizing(QQQ, DAY)) is None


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
