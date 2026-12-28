"""QQQ sizes from the daily fund snapshot with no contract cap; preview_sizing."""
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.db.base import init_db, session_scope
from app.db.models import FundSnapshot, QqqSpreadSession, TradeRecord
from app.services import fund_allocation as fa
from app.strategies.qqq_credit_spread import store
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed,
                                          day_bars, make, run_until)

QKEY = "qqq_credit_spread"


def fs(position, fund):
    return fa.FundSizing(snapshot_date=DAY, equity=fund * 2, percent=50.0, fund=fund,
                         position=position, unit="spread", per_unit=1000.0)


@pytest_asyncio.fixture(autouse=True)
async def _db():
    await init_db()
    for _ in range(2):          # before and after each test
        async with session_scope() as db:
            await db.execute(delete(FundSnapshot))
            await db.execute(delete(QqqSpreadSession).where(QqqSpreadSession.strategy_key == KEY))
            await db.execute(delete(TradeRecord).where(TradeRecord.strategy_key == KEY))
        if _ == 0:
            yield


def _runner(fund_fn, max_contracts=1):
    clock = FakeClock(PLAN.open + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=max_contracts,
             hold_to_expiry=True)        # as live: with hold off the day trades 1 spread
    r.fund_fn = fund_fn
    return r, clock, broker


@pytest.mark.asyncio
async def test_qqq_trades_snapshot_position_uncapped():
    async def fund_fn(d):
        return fs(40, 40000.0)
    r, clock, broker = _runner(fund_fn, max_contracts=1)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits[0]["qty"] == 40
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["fund"] == {"snapshot_date": DAY.isoformat(), "equity": 80000.0,
                                    "percent": 50.0, "fund": 40000.0, "position": 40}


@pytest.mark.asyncio
async def test_qqq_without_fund_fn_keeps_fixed_max_contracts():
    r, clock, broker = _runner(None, max_contracts=3)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits[0]["qty"] == 3
    assert "fund" not in (await store.get_session(KEY, DAY))["data"]


@pytest.mark.asyncio
async def test_qqq_fund_too_small_skips():
    async def fund_fn(d):
        return fs(0, 800.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == "fund too small: $800.00 < $1,000"
    assert broker.submits == [] and r.alerts == []


@pytest.mark.asyncio
async def test_qqq_fund_unavailable_skips_with_alert():
    async def fund_fn(d):
        return None
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped"
    assert sess["reason"] == "fund snapshot unavailable: Alpaca equity not readable"
    assert broker.submits == [] and len(r.alerts) == 1
    assert "fund snapshot unavailable" in r.alerts[0]


@pytest.mark.asyncio
async def test_qqq_sizing_reports_fund(monkeypatch):
    from app.services import strategy_summary
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: DAY)
    strat = QqqCreditSpreadStrategy()

    async def down():
        return None
    monkeypatch.setattr(fa, "read_equity", down)
    sz = await strat.sizing(None)
    assert sz["method"] == "fund_allocation" and sz["editable"] is False
    assert sz["amount"] is None and sz["units"] is None and sz["basis"] is None

    fa.reset_equity_cache()

    async def live():
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    sz = await strat.sizing(None)
    assert sz["basis"] == "projected" and sz["amount"] == 20000.0 and sz["units"] == 20
    assert sz["unit_label"] == "spread"
    await _add_snapshot(DAY, 100000.0)
    sz = await strat.sizing(None)
    assert sz["basis"] == "today" and sz["amount"] == 50000.0 and sz["units"] == 50


async def _add_snapshot(day, equity, allocations=None):
    async with session_scope() as db:
        db.add(FundSnapshot(
            session_date=day, equity=equity, taken_at=datetime.now(timezone.utc), source="scheduled",
            allocations=allocations if allocations is not None else
            fa.compute(equity, {"xsp_iron_fly": 50.0, QKEY: 50.0})))


@pytest.mark.asyncio
async def test_preview_snapshot_without_key_never_falls_through(monkeypatch):
    calls = []

    async def live():
        calls.append(1)
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    await _add_snapshot(DAY, 100000.0, allocations=fa.compute(100000.0, {"xsp_iron_fly": 100.0}))
    pv = await fa.preview_sizing(QKEY, DAY)
    assert pv["basis"] == "today" and pv["amount"] is None and pv["units"] is None
    assert pv["snapshot_date"] == DAY.isoformat() and calls == []


@pytest.mark.asyncio
async def test_preview_unavailable_and_projected(monkeypatch):
    async def down():
        return None
    monkeypatch.setattr(fa, "read_equity", down)
    pv = await fa.preview_sizing(QKEY, DAY)
    assert pv["basis"] is None and pv["amount"] is None and pv["units"] is None
    fa.reset_equity_cache()

    async def live():
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    pv = await fa.preview_sizing(QKEY, DAY)
    assert pv == {"basis": "projected", "amount": 20000.0, "units": 20, "max_units": None,
                  "unit_label": "spread",
                  "percent": 50.0, "equity": 40000.0, "snapshot_date": None}
    async with session_scope() as db:      # a preview never creates a snapshot
        from sqlalchemy import select
        assert (await db.execute(select(FundSnapshot))).first() is None


@pytest.mark.asyncio
async def test_preview_equity_read_is_cached_30s(monkeypatch):
    calls = []

    async def live():
        calls.append(1)
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    clock = [1000.0]
    monkeypatch.setattr(fa, "_monotonic", lambda: clock[0])
    await fa.preview_sizing(QKEY, DAY)
    clock[0] += 29
    await fa.preview_sizing("xsp_iron_fly", DAY)
    assert len(calls) == 1
    clock[0] += 2
    await fa.preview_sizing(QKEY, DAY)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_build_runner_wires_fund_fn(monkeypatch):
    calls = []

    async def stub(key, day):
        calls.append((key, day))
        return "stub"
    monkeypatch.setattr(fa, "fund_sizing", stub)
    r = QqqCreditSpreadStrategy().build_runner()
    assert r.fund_fn is not None and await r.fund_fn(DAY) == "stub"
    assert calls == [(QKEY, DAY)]


@pytest.mark.asyncio
async def test_qqq_fund_retries_within_grace_then_trades():
    calls = []

    async def fund_fn(d):
        calls.append(1)
        return None if len(calls) < 3 else fs(2, 2000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert len(calls) == 3 and broker.submits[0]["qty"] == 2 and r.alerts == []
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_qqq_fund_never_available_retries_to_deadline_one_alert():
    calls = []

    async def fund_fn(d):
        calls.append(clock.now())
        return None
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    deadline = PLAN.entry + timedelta(minutes=r.p.grace_minutes)
    assert len(calls) > 3 and max(calls) < deadline
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "fund snapshot unavailable" in sess["reason"]
    assert broker.submits == [] and len(r.alerts) == 1


@pytest.mark.asyncio
async def test_qqq_slow_fund_read_past_deadline_sends_no_order():
    calls = []

    async def fund_fn(d):
        calls.append(1)
        if len(calls) < 3:
            return None
        clock.t = PLAN.entry + timedelta(minutes=r.p.grace_minutes, seconds=3)   # slow read
        return fs(2, 2000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped"
    assert sess["reason"] == "entry window closed while waiting for the fund snapshot"
    assert broker.submits == [] and r.alerts == []


@pytest.mark.asyncio
async def test_qqq_entry_block_during_retries_skips_after_success():
    calls = []

    async def fund_fn(d):
        calls.append(1)
        if len(calls) < 3:
            return None
        r.entry_guard_fn = lambda: "guard now blocking"
        return fs(2, 2000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == "guard now blocking"
    assert broker.submits == []


# The minimum rule's floor (the PM, for the user, 12-23): below one $1,000 unit QQQ sizes
# 1 spread only when the fund covers that spread's WORST-CASE max loss - at min_credit (the
# lowest credit the entry walk accepts, 0.02), not the first order's credit:
# (1 - 0.02) x 100 + 4 fills' fees = $98.00 here (fees 0), $98.16 at $0.04.
@pytest.mark.asyncio
@pytest.mark.parametrize("fund", [800.0, 98.0])
async def test_min_rule_a_fund_covering_the_worst_case_max_loss_trades_one(fund):
    async def fund_fn(d):
        return fs(1, fund)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits and broker.submits[0]["qty"] == 1
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["min_rule"] == {"fund": fund, "max_loss": 98.0, "min_credit": 0.02,
                                        "first_credit": 0.25}


@pytest.mark.asyncio
@pytest.mark.parametrize("fund", [50.0, 75.0, 97.99])
async def test_min_rule_a_fund_below_the_worst_case_skips_with_no_order(fund):
    """$75 covers the max loss at the first order's 0.25 credit ($75) - not the worst case
    a lower fill could carry: skipped."""
    async def fund_fn(d):
        return fs(1, fund)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped"
    assert sess["reason"] == (f"fund too small to cover one spread's max loss "
                              f"(${fund:,.2f} < $98.00)")
    assert broker.submits == [] and r.alerts == []
    assert any("fund too small to cover one spread's max loss" in m for m in r.journal)


@pytest.mark.asyncio
async def test_min_rule_the_max_loss_counts_the_fees():
    async def fund_fn(d):
        return fs(1, 98.10)
    clock = FakeClock(PLAN.open + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, fees_per_contract=0.04)      # 4 fills x $0.04
    r.fund_fn = fund_fn
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "($98.10 < $98.16)" in sess["reason"]


@pytest.mark.asyncio
async def test_min_rule_does_not_apply_at_or_above_one_unit():
    async def fund_fn(d):
        return fs(1, 1000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits and "min_rule" not in (await store.get_session(KEY, DAY))["data"]


# CODE REVIEWER on #190: the floor with PRODUCTION pricing - the natural entry with the
# +1c first order (QqqSpreadParams defaults; fees $0.04). The fake book's natural is 0.22,
# the first order goes out at 0.23; the floor is the worst case at min_credit, $98.16,
# whatever the first order's credit.
def _prod_runner(fund):
    async def fund_fn(d):
        return fs(1, fund)
    clock = FakeClock(PLAN.open + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural", improve_cents=1,
             fees_per_contract=0.04)
    r.fund_fn = fund_fn
    return r, clock, broker


@pytest.mark.asyncio
async def test_min_rule_with_production_pricing_trades_at_the_worst_case():
    r, clock, broker = _prod_runner(98.16)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert broker.submits[0]["price"] == pytest.approx(0.23)           # natural 0.22 + 1c
    assert sess["data"]["min_rule"] == {"fund": 98.16, "max_loss": 98.16, "min_credit": 0.02,
                                        "first_credit": 0.23}


@pytest.mark.asyncio
@pytest.mark.parametrize("fund", [77.16, 98.10])
async def test_min_rule_with_production_pricing_skips_below_the_worst_case(fund):
    """$77.16 covers the first order's max loss ((1 - 0.23) x 100 + fees) but not the worst
    case: skipped, no order."""
    r, clock, broker = _prod_runner(fund)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and f"(${fund:,.2f} < $98.16)" in sess["reason"]
    assert broker.submits == []
