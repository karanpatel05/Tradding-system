"""Fund allocation: per-strategy percentage storage and the sizing formulas."""
import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import FundAllocation
from app.services import fund_allocation as fa

# XSP is archived: the listed strategies are XSP and QQQ.
XSP, QQQ = "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture(autouse=True)
def _two_strategies(monkeypatch):
    """The split between two strategies. Range-edge, 0% until the user gives it a share, has its
    own tests (test_qqq_strategy_list, test_range_edge_strategy)."""
    monkeypatch.delitem(fa.UNIT_CAPITAL, "qqq_range_edge")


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
    assert fa.position_for(40000, 1000) == 40
    assert fa.position_for(0, 1000) == 0


@pytest.mark.parametrize("key", [QQQ, XSP])
def test_minimum_rule_trades_one_below_a_unit(key):
    """The user's rule (2026-12-22): a positive fund below one unit trades 1, not 0;
    at or above the unit it's the usual floor; never more than 1 from the rule."""
    unit = fa.UNIT_CAPITAL[key]
    assert fa.position_for(unit - 0.01, unit) == 1 and fa.min_rule_applies(unit - 0.01, unit)
    assert fa.position_for(0.01, unit) == 1
    assert fa.position_for(unit, unit) == 1 and not fa.min_rule_applies(unit, unit)
    assert fa.position_for(2.5 * unit, unit) == 2 and not fa.min_rule_applies(2.5 * unit, unit)
    for none in (0, -5.0):
        assert fa.position_for(none, unit) == 0 and not fa.min_rule_applies(none, unit)


def test_xsp_is_one_fly_per_3000_with_one_below():
    """The user's XSP sizing (2026-12-22): 1 fly per $3,000, and 1 below $3,000."""
    unit = fa.UNIT_CAPITAL[XSP]
    assert unit == 3000.0
    assert [fa.position_for(f, unit) for f in (2999.0, 3000.0, 5999.99, 9000.0)] == [1, 1, 1, 3]


def test_compute_marks_the_minimum_rule():
    out = fa.compute(1500.0, {XSP: 50, QQQ: 50})       # $750 each: both below one unit
    assert out[QQQ]["position"] == 1 and out[QQQ]["min_rule"] is True
    assert out[XSP]["position"] == 1 and out[XSP]["min_rule"] is True
    assert fa.compute(100000, {QQQ: 100})[QQQ]["min_rule"] is False


def test_compute_60_40():
    out = fa.compute(100000, {XSP: 60, QQQ: 40})
    assert out[XSP] == {"percent": 60, "fund": 60000.0, "position": 20, "min_rule": False,
                        "unit": "fly", "per_unit": 3000.0}
    assert out[QQQ]["fund"] == 40000.0 and out[QQQ]["position"] == 40


def test_default_is_even_split_unsaved(db):
    assert asyncio.run(fa.get_percents()) == ({XSP: 50.0, QQQ: 50.0}, False)


def test_save_requires_exactly_100(db):
    with pytest.raises(fa.AllocationError, match="90.00"):
        asyncio.run(fa.save_percents({XSP: 60, QQQ: 30}))


@pytest.mark.parametrize("bad", [
    {XSP: 100},
    {XSP: 50, QQQ: 50, "strategy_2": 0},
    {XSP: 101, QQQ: -1},
    {XSP: -1, QQQ: 101},
    {XSP: 0, QQQ: 100.5},
    {XSP: float("nan"), QQQ: 50},
    {XSP: "50", QQQ: 50},
    {XSP: True, QQQ: 99},
])
def test_save_rejects_missing_unknown_and_out_of_range(db, bad):
    with pytest.raises(fa.AllocationError):
        asyncio.run(fa.save_percents(bad))
    assert asyncio.run(fa.get_percents())[1] is False


def test_save_then_get(db):
    assert asyncio.run(fa.save_percents({XSP: 70, QQQ: 30})) == {XSP: 70.0, QQQ: 30.0}
    assert asyncio.run(fa.get_percents()) == ({XSP: 70.0, QQQ: 30.0}, True)
    asyncio.run(fa.save_percents({XSP: 33.333, QQQ: 66.667}))
    assert asyncio.run(fa.get_percents()) == ({XSP: 33.33, QQQ: 66.67}, True)


def test_unlisted_saved_row_is_ignored(db):
    async def go():
        async with session_scope() as s:
            s.add(FundAllocation(strategy_key="spy_iron_fly", percent=50.0))   # archived
        await fa.save_percents({XSP: 60, QQQ: 40})
        return await fa.get_percents()
    assert asyncio.run(go()) == ({XSP: 60.0, QQQ: 40.0}, True)


@pytest.mark.parametrize("qqq,ok", [(49.99, True), (50.01, True), (49.98, False), (50.02, False)])
def test_total_tolerance_boundary(db, qqq, ok):
    if ok:
        assert asyncio.run(fa.save_percents({XSP: 50, QQQ: qqq})) == {XSP: 50.0, QQQ: qqq}
    else:
        with pytest.raises(fa.AllocationError):
            asyncio.run(fa.save_percents({XSP: 50, QQQ: qqq}))


def test_listed_keys_only_those_with_unit_capital(db, monkeypatch):
    class S:
        def __init__(self, key):
            self.key = key
    monkeypatch.setattr(fa, "tracked", lambda strategies: [S(XSP), S(QQQ), S("third_ready")])
    assert fa.listed_keys() == [XSP, QQQ]
    percents, _ = asyncio.run(fa.get_percents())
    assert set(fa.compute(100000.0, percents)) == {XSP, QQQ}


def test_default_percents_total_exactly_100():
    assert fa.default_percents([XSP, QQQ]) == {XSP: 50.0, QQQ: 50.0}
    assert fa.default_percents(["a", "b", "c"]) == {"a": 33.33, "b": 33.33, "c": 33.34}
    assert fa.default_percents([]) == {}


def test_archived_spy_is_not_listed(db):
    assert fa.listed_keys() == [QQQ, XSP]
    with pytest.raises(fa.AllocationError, match="Unknown strategy: spy_iron_fly"):
        asyncio.run(fa.save_percents({XSP: 50, QQQ: 50, "spy_iron_fly": 0}))


def test_table_saved_before_the_switch_gives_xsp_zero(db):
    """A SPY 50 / QQQ 50 table saved before SPY was archived: the SPY row is ignored,
    QQQ keeps its 50% and XSP gets 0% (no strategy sizes up on its own). It totals 50%
    until the operator saves XSP's share."""
    async def go():
        async with session_scope() as s:
            s.add(FundAllocation(strategy_key="spy_iron_fly", percent=50.0))
            s.add(FundAllocation(strategy_key=QQQ, percent=50.0))
        before = await fa.get_percents()
        await fa.save_percents({XSP: 50, QQQ: 50})
        return before, await fa.get_percents()
    before, after = asyncio.run(go())
    assert before == ({XSP: 0.0, QQQ: 50.0}, True)
    assert fa.compute(100000.0, before[0])[XSP]["position"] == 0
    assert after == ({XSP: 50.0, QQQ: 50.0}, True)
