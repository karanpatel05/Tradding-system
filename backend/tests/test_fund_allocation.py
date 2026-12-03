"""Fund allocation: per-strategy percentage storage and the sizing formulas."""
import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import FundAllocation
from app.services import fund_allocation as fa

SPY, XSP, QQQ = "spy_iron_fly", "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/alloc.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(init_db())
    yield
    asyncio.run(engine.dispose())


def test_position_floors():
    assert fa.position_for(4999.99, 1000) == 4
    assert fa.position_for(5000.0, 5000) == 1
    assert fa.position_for(4999.99, 5000) == 0
    assert fa.position_for(40000, 1000) == 40
    assert fa.position_for(0, 1000) == 0


def test_compute_60_40():
    out = fa.compute(100000, {SPY: 60, QQQ: 40})
    assert out[SPY] == {"percent": 60, "fund": 60000.0, "position": 12,
                        "unit": "fly", "per_unit": 5000.0}
    assert out[QQQ]["fund"] == 40000.0 and out[QQQ]["position"] == 40


def test_default_is_even_split_unsaved(db):
    """Three listed strategies: thirds, totalling exactly 100 (the last listed key, XSP,
    takes the remainder), and the default saves as it is."""
    percents, saved = asyncio.run(fa.get_percents())
    assert (percents, saved) == ({QQQ: 33.33, SPY: 33.33, XSP: 33.34}, False)
    assert round(sum(percents.values()), 2) == 100.0
    assert asyncio.run(fa.save_percents(percents)) == percents


def test_default_percents_total_exactly_100():
    assert fa.default_percents([SPY, QQQ]) == {SPY: 50.0, QQQ: 50.0}
    assert fa.default_percents(["a", "b", "c"]) == {"a": 33.33, "b": 33.33, "c": 33.34}
    assert fa.default_percents(["a", "b", "c", "d", "e", "f", "g"])["g"] == 14.32
    assert fa.default_percents([]) == {}


def test_saved_two_key_table_gives_a_new_listed_key_zero(db):
    """A table saved before XSP was listed (SPY/QQQ) still totals 100: XSP gets 0% until
    the operator moves SPY's share to it."""
    async def go():
        async with session_scope() as s:
            s.add(FundAllocation(strategy_key=SPY, percent=50.0))
            s.add(FundAllocation(strategy_key=QQQ, percent=50.0))
        before = await fa.get_percents()
        await fa.save_percents({SPY: 0, XSP: 50, QQQ: 50})
        return before, await fa.get_percents()
    before, after = asyncio.run(go())
    assert before == ({SPY: 50.0, XSP: 0.0, QQQ: 50.0}, True)
    assert sum(before[0].values()) == 100.0
    assert after == ({SPY: 0.0, XSP: 50.0, QQQ: 50.0}, True)
    alloc = fa.compute(100000.0, after[0])
    assert alloc[XSP] == {"percent": 50.0, "fund": 50000.0, "position": 10,
                          "unit": "fly", "per_unit": 5000.0}
    assert alloc[SPY]["position"] == 0


def test_save_requires_exactly_100(db):
    with pytest.raises(fa.AllocationError, match="90.00"):
        asyncio.run(fa.save_percents({SPY: 60, XSP: 0, QQQ: 30}))
    with pytest.raises(fa.AllocationError, match="Missing percentage for: xsp_iron_fly"):
        asyncio.run(fa.save_percents({SPY: 50, QQQ: 50}))


@pytest.mark.parametrize("bad", [
    {SPY: 100},
    {SPY: 50, XSP: 0, QQQ: 50, "strategy_2": 0},
    {SPY: 101, XSP: 0, QQQ: -1},
    {SPY: -1, XSP: 0, QQQ: 101},
    {SPY: 0, XSP: 0, QQQ: 100.5},
    {SPY: float("nan"), XSP: 0, QQQ: 50},
    {SPY: "50", XSP: 0, QQQ: 50},
    {SPY: True, XSP: 0, QQQ: 99},
])
def test_save_rejects_missing_unknown_and_out_of_range(db, bad):
    with pytest.raises(fa.AllocationError):
        asyncio.run(fa.save_percents(bad))
    assert asyncio.run(fa.get_percents())[1] is False


def test_save_then_get(db):
    assert asyncio.run(fa.save_percents({SPY: 70, XSP: 0, QQQ: 30})) == {
        SPY: 70.0, XSP: 0.0, QQQ: 30.0}
    assert asyncio.run(fa.get_percents()) == ({SPY: 70.0, XSP: 0.0, QQQ: 30.0}, True)
    asyncio.run(fa.save_percents({SPY: 33.333, XSP: 0, QQQ: 66.667}))
    assert asyncio.run(fa.get_percents()) == ({SPY: 33.33, XSP: 0.0, QQQ: 66.67}, True)


def test_unlisted_saved_row_is_ignored(db):
    async def go():
        async with session_scope() as s:
            s.add(FundAllocation(strategy_key="strategy_2", percent=50.0))
        await fa.save_percents({SPY: 60, XSP: 0, QQQ: 40})
        return await fa.get_percents()
    assert asyncio.run(go()) == ({SPY: 60.0, XSP: 0.0, QQQ: 40.0}, True)


@pytest.mark.parametrize("qqq,ok", [(49.99, True), (50.01, True), (49.98, False), (50.02, False)])
def test_total_tolerance_boundary(db, qqq, ok):
    if ok:
        assert asyncio.run(fa.save_percents({SPY: 50, XSP: 0, QQQ: qqq})) == {
            SPY: 50.0, XSP: 0.0, QQQ: qqq}
    else:
        with pytest.raises(fa.AllocationError):
            asyncio.run(fa.save_percents({SPY: 50, XSP: 0, QQQ: qqq}))


def test_listed_keys_only_those_with_unit_capital(db, monkeypatch):
    class S:
        def __init__(self, key):
            self.key = key
    monkeypatch.setattr(fa, "tracked", lambda strategies: [S(SPY), S(QQQ), S("third_ready")])
    assert fa.listed_keys() == [SPY, QQQ]
    percents, _ = asyncio.run(fa.get_percents())
    assert set(fa.compute(100000.0, percents)) == {SPY, QQQ}
