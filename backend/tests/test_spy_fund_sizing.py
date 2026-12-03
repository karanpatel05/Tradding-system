"""SPY sizes from the daily fund snapshot; max-loss and buying-power checks still apply."""
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.db.base import init_db, session_scope
from app.db.models import FundSnapshot
from app.services import fund_allocation as fa
from app.strategies.iron_fly import calendar
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.strategy import SpyIronFlyStrategy
from tests.fly_fakes import stub_expiry
from tests.test_spy_fly_runner import KEY, MONDAY, _clean, setup_day

LIMIT = 1000.0


def fs(position, fund, day=MONDAY):
    return fa.FundSizing(snapshot_date=day, equity=fund * 2, percent=50.0, fund=fund,
                         position=position, unit="fly", per_unit=5000.0)


def test_size_from_position():
    s = L.size_from_position(12, 60000, 600, max_daily_loss_per_contract=LIMIT)
    assert s.quantity == 12 and s.by_equity == 12
    s = L.size_from_position(12, 6000, 600, max_daily_loss_per_contract=LIMIT)
    assert s.quantity == 10 and s.by_buying_power == 10 and s.by_equity == 12
    s = L.size_from_position(0, 4000, 600, max_daily_loss_per_contract=LIMIT)
    assert s.quantity == 0 and s.reason == "fund too small: $4,000.00 < $5,000"
    s = L.size_from_position(3, 15000, 1200, max_daily_loss_per_contract=LIMIT)
    assert s.quantity == 0 and "exceeds max_daily_loss_per_contract" in s.reason


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    stub_expiry(monkeypatch)
    await init_db()
    await _clean()
    async with session_scope() as db:
        await db.execute(delete(FundSnapshot))
    yield
    await _clean()
    async with session_scope() as db:
        await db.execute(delete(FundSnapshot))


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_close", [True, False], ids=["flatten", "hold_to_expiry"])
async def test_runner_uses_fund_fn(pre_close):
    runner, *_ = setup_day(pre_close=pre_close)
    seen = []

    async def fund_fn(d):
        seen.append(d)
        return fs(3, 15000.0)
    runner.fund_fn = fund_fn
    s = await runner.run_session(MONDAY)
    assert seen and s["contracts"] == 3
    assert runner._daily_loss_limit(s) == 3000.0
    stored = await store.get_session(KEY, MONDAY)
    for rec in (s["reconciliation"], stored["reconciliation"]):
        assert rec["fund"] == {
            "snapshot_date": MONDAY.isoformat(), "equity": 30000.0, "percent": 50.0,
            "fund": 15000.0, "position": 3}
    if not pre_close:
        assert stored["reconciliation"]["exit_policy"] == "broker_expiry"


@pytest.mark.asyncio
async def test_runner_fund_unavailable_retries_then_skips_with_alert():
    runner, *_ = setup_day()
    alerts, calls = [], []

    async def alert(kind, msg, data=None):
        alerts.append((kind, msg))

    async def fund_fn(d):
        calls.append(d)
        return None
    runner.alert_fn, runner.fund_fn = alert, fund_fn
    s = await runner.run_session(MONDAY)
    assert len(calls) > 1                       # re-checked inside the grace window
    assert s["status"] == "skipped" and s["contracts"] in (0, None)
    assert "fund snapshot unavailable: Alpaca equity not readable" in s["reason"]
    assert [k for k, _ in alerts].count("spy_fly_fund") == 1


@pytest.mark.asyncio
async def test_runner_fund_too_small_skips_without_alert():
    runner, *_ = setup_day()
    alerts = []

    async def alert(kind, msg, data=None):
        alerts.append(kind)

    async def fund_fn(d):
        return fs(0, 4000.0)
    runner.alert_fn, runner.fund_fn = alert, fund_fn
    s = await runner.run_session(MONDAY)
    assert s["status"] == "skipped" and "fund too small: $4,000.00 < $5,000" in s["reason"]
    assert "spy_fly_fund" not in alerts


@pytest.mark.asyncio
async def test_runner_caps_snapshot_position_by_buying_power():
    runner, _broker, _feed, clock = setup_day()

    async def fund_fn(d):
        return fs(12, 1500.0)
    runner.fund_fn = fund_fn
    plan, why, _perm = await runner._plan(MONDAY, calendar.close_time(MONDAY))
    assert plan, why
    max_loss = plan["max_loss_est"]
    cap = int(1500.0 // max_loss)
    assert 0 < cap < 12 and plan["qty"] == cap
    assert plan["sizing"]["by_equity"] == 12 and plan["sizing"]["by_buying_power"] == cap


@pytest.mark.asyncio
async def test_runner_without_fund_fn_uses_equity_fn():
    runner, *_ = setup_day()
    s = await runner.run_session(MONDAY)
    assert s["contracts"] >= 1 and "fund" not in (s["reconciliation"] or {})


def test_daily_loss_limit_scales_with_snapshot_flies():
    runner, *_ = setup_day()
    assert runner._daily_loss_limit({"contracts": 3}) == 3000.0


def _snapshot(day, equity=100000.0, spy_pct=50.0):
    return FundSnapshot(session_date=day, equity=equity, taken_at=datetime.now(timezone.utc), source="scheduled",
                        allocations=fa.compute(equity, {"spy_iron_fly": spy_pct, "qqq_credit_spread": 100 - spy_pct}))


@pytest.mark.asyncio
async def test_strategy_sizing_reports_fund(monkeypatch):
    from app.services import strategy_summary
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: MONDAY)
    strat = SpyIronFlyStrategy()

    async def equity_down():
        return None
    monkeypatch.setattr(fa, "read_equity", equity_down)
    sz = await strat.sizing(None)
    assert sz["method"] == "fund_allocation" and sz["editable"] is False
    assert sz["amount"] is None and sz["units"] is None

    async def live():
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    sz = await strat.sizing(None)
    # Three listed strategies (SPY, XSP, QQQ), nothing saved: SPY's default share is 33.33%.
    assert sz["basis"] == "projected" and sz["amount"] == 13332.0 and sz["units"] == 2
    async with session_scope() as db:      # a GET never created a snapshot
        from sqlalchemy import select
        assert (await db.execute(select(FundSnapshot))).first() is None
        db.add(_snapshot(MONDAY))
    sz = await strat.sizing(None)
    assert sz["basis"] == "today" and sz["amount"] == 50000.0 and sz["units"] == 10
