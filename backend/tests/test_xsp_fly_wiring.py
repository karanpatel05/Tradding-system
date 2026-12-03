"""XSP iron fly wiring: registry and routes, params, tick rule, live-wiring construction
(fund_fn for its own key), sizing preview, startup recovery's fly keys, alert kinds,
and the ledger dropping expired (cash-settled) XSP legs. No broker or order calls.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_xsp_wiring.db ../.venv/bin/python -m pytest tests/test_xsp_fly_wiring.py
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import IronFlySession
from app.strategies.iron_fly.params import IronFlyParams

KEY = "xsp_iron_fly"
ET_CLOSE = datetime(2026, 11, 23, 21, 0, tzinfo=timezone.utc)      # 16:00 ET


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/xsp.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(init_db())
    yield
    asyncio.run(engine.dispose())


# --- registry and routes ------------------------------------------------------------
def test_registry_lists_xsp_beside_spy():
    from app.services.strategy_positions import tracked
    from app.strategies import registry
    from app.strategies.iron_fly import IronFlyStrategy, SpyIronFlyStrategy, XspIronFlyStrategy
    xsp, spy = registry.get_strategy(KEY), registry.get_strategy("spy_iron_fly")
    assert isinstance(xsp, XspIronFlyStrategy) and isinstance(spy, SpyIronFlyStrategy)
    assert isinstance(xsp, IronFlyStrategy) and isinstance(spy, IronFlyStrategy)
    assert (xsp.key, xsp.name, xsp.universe) == (KEY, "XSP 0DTE Iron Fly", ("XSP",))
    assert xsp.ready and xsp.managed_exit and not xsp.archived
    assert xsp.params.ticker == "XSP" and spy.params.ticker == "SPY"
    assert {s.key for s in tracked(registry.list_strategies())} >= {KEY, "spy_iron_fly"}
    text = " ".join([xsp.description, *xsp.rules, xsp.exit_logic]).lower()
    assert "cash" in text and "intrinsic" in text and "no assignment or delivery" in text
    assert "floor(fund / $5,000)" in text
    assert "stop-limit" in text and "never a market order" in text      # capped take-over


def test_routes_include_xsp():
    from app.main import app
    paths = {getattr(r, "path", "") for r in app.routes}
    for key in (KEY, "spy_iron_fly"):
        assert f"/api/strategies/{key}/sessions" in paths
        assert f"/api/strategies/{key}/clear-halt" in paths


def test_xsp_halt_is_its_own_flag(db):
    from app.strategies.iron_fly import store
    assert store._HALT_FLAGS[KEY] == "xsp_fly_halt" and store.FLY_KEYS == ("spy_iron_fly", KEY)

    async def go():
        await store.set_halt("test", key=KEY)
        return (await store.halt_reason(key=KEY), await store.halt_reason(key="spy_iron_fly"),
                await store.clear_halt(key=KEY), await store.halt_reason(key=KEY))
    assert asyncio.run(go()) == ("test", None, True, None)


def test_sessions_route_and_clear_halt(db):
    from app.main import app
    from app.strategies.iron_fly import store
    from app.strategies.registry import seed_strategy_state
    asyncio.run(seed_strategy_state())
    asyncio.run(store.set_halt("max_daily_loss", key=KEY))
    c = TestClient(app)
    body = c.get(f"/api/strategies/{KEY}/sessions").json()
    assert body["halt"] == "max_daily_loss" and body["sessions"] == []
    assert body["mode"] == "alpaca_paper"
    assert c.post(f"/api/strategies/{KEY}/clear-halt").json() == {"cleared": True}
    assert c.get(f"/api/strategies/{KEY}/sessions").json()["halt"] is None


def test_xsp_error_alert_kind_is_an_error():
    from app.services import alerts
    assert {"xsp_fly_error", "spy_fly_error"} <= alerts._ERROR_KINDS


# --- params and ticks ---------------------------------------------------------------
def test_for_xsp_holds_to_cash_settlement_whatever_the_settings(monkeypatch):
    from app.config import get_settings
    s = get_settings()
    for name, value in (("xsp_fly_close_before_settlement", True), ("xsp_fly_stop_mult", 2.0),
                        ("xsp_fly_stop_trigger", "mark"), ("xsp_fly_broker_stops", True),
                        ("xsp_fly_stop_close_market", True), ("xsp_fly_wing_width", 5.0),
                        ("xsp_fly_max_daily_loss_per_contract", 1200.0)):
        monkeypatch.setattr(s, name, value)
    p = IronFlyParams.for_xsp(s)
    assert (p.ticker, p.close_before_settlement, p.stop_mult, p.stop_trigger) == (
        "XSP", False, 1.5, "ask")
    assert p.broker_stops is True and p.stop_close_market is False   # never a market close
    assert (p.settlement_delay_seconds, p.settlement_timeout_minutes) == (60.0, 60.0)
    # The rest still comes from the shared XSP_FLY_* settings.
    assert p.wing_width == 5.0 and p.max_daily_loss_per_contract == 1200.0
    assert p.capital_per_fly == 5000.0 and p.mode == "alpaca_paper"
    assert p.validate() == []
    spy = IronFlyParams.for_spy(s)                     # SPY still follows the settings
    assert spy.ticker == "SPY" and spy.broker_stops is True and spy.stop_close_market is True
    monkeypatch.setattr(s, "xsp_fly_broker_stops", False)          # XSP follows the setting
    assert IronFlyParams.for_xsp(s).broker_stops is False


def test_validate_accepts_spy_and_xsp_only():
    assert IronFlyParams(ticker="XSP").validate() == []
    assert IronFlyParams(ticker="SPY").validate() == []
    assert IronFlyParams(ticker="SPX").validate() == ["unsupported iron fly underlying (SPY or XSP only)"]
    # The 30-minute pre-close rule is SPY's (pre-expiry orders); XSP can flatten at 15:58.
    assert IronFlyParams(ticker="XSP", close_before_settlement=True).validate() == []
    assert IronFlyParams(ticker="SPY", close_before_settlement=True).validate()


def test_xsp_tick_rule():
    from app.strategies.iron_fly.alpaca_executor import option_tick
    assert [option_tick(p, "XSP") for p in (0.03, 2.99, 3.00, 3.05, 7.2)] == [
        0.01, 0.01, 0.05, 0.05, 0.05]
    assert {option_tick(p, "SPY") for p in (0.03, 2.99, 3.00, 7.2)} == {0.01}
    assert {option_tick(p) for p in (0.03, 2.99, 3.00, 7.2)} == {0.01}     # default: SPY


# --- live wiring and sizing ---------------------------------------------------------
def test_build_runner_wires_alpaca_executor_live_feed_and_its_own_fund_fn(monkeypatch):
    from app.services import fund_allocation
    from app.strategies.iron_fly import XspIronFlyStrategy
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor
    from app.strategies.iron_fly.feed import TastytradeFeed
    calls = []

    async def stub(key, day):
        calls.append((key, day))
        return "stub"
    monkeypatch.setattr(fund_allocation, "fund_sizing", stub)
    r = XspIronFlyStrategy(IronFlyParams(ticker="XSP")).build_runner()
    assert isinstance(r.ex, AlpacaFlyExecutor) and isinstance(r.feed, TastytradeFeed)
    assert r.ex.port.key == KEY and r.key == KEY and r.p.ticker == "XSP"
    assert r.physical_delivery is False and r.entries_paused_fn is not None
    d = date(2026, 11, 20)
    assert asyncio.run(r.fund_fn(d)) == "stub" and calls == [(KEY, d)]


def test_strategy_sizing_previews_floor_fund_over_5000(db, monkeypatch):
    from app.services import fund_allocation as fa
    from app.services import strategy_summary
    from app.strategies.iron_fly import XspIronFlyStrategy
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: date(2026, 11, 23))

    async def live():
        return 60000.0
    monkeypatch.setattr(fa, "read_equity", live)
    asyncio.run(fa.save_percents({KEY: 50, "qqq_credit_spread": 50}))
    sz = asyncio.run(XspIronFlyStrategy(IronFlyParams(ticker="XSP")).sizing(None))
    assert sz["method"] == "fund_allocation" and sz["editable"] is False
    assert sz["basis"] == "projected" and sz["amount"] == 30000.0 and sz["units"] == 6
    assert sz["unit_label"] == "fly" and sz["rule"]["capital_per_unit"] == 5000.0


# --- startup recovery and the ledger ------------------------------------------------
def test_startup_recovery_counts_open_xsp_session_fills(db):
    """recovery.local_open_positions reads the XSP fly's session fills (like SPY's), not
    its leg TradeRecords, and drops XSP legs past expiry."""
    from app.engine import recovery

    def legs(exp: str):
        return [{"role": "short_call", "symbol": f".XSP{exp}C600", "action": "SELL",
                 "occ": f"XSP   {exp}C00600000", "right": "C", "strike": 600.0, "qty": 2,
                 "status": "open"}]

    def fills(exp: str):
        return [{"symbol": f".XSP{exp}C600", "side": "SELL", "qty": 2, "kind": "entry",
                 "role": "short_call"}]

    async def go():
        async with session_scope() as db_:
            for d, exp in ((date(2030, 1, 18), "300118"), (date(2026, 11, 20), "261120")):
                db_.add(IronFlySession(strategy_key=KEY, session_date=d, status="open",
                                       mode="alpaca_paper", ticker="XSP", contracts=2,
                                       legs=legs(exp), fills=fills(exp)))
        return await recovery.local_open_positions()
    assert asyncio.run(go()) == {"XSP300118C00600000": -2}


def test_ledger_drops_expired_xsp_legs(monkeypatch):
    """A held XSP leg settles to cash with no closing order: after its expiry close the
    app's order-fill ledger drops it (CASH_SETTLED_ROOTS), unless asked for expired."""
    from app.broker import ledger
    call, put = "XSP261123C00600000", "XSP261123P00590000"
    entry = {"id": "o1", "order_class": "mleg", "status": "filled", "legs": [
        {"symbol": call, "side": "sell", "filled_qty": "1"},
        {"symbol": put, "side": "buy", "filled_qty": "1"}]}

    async def orders(status="all", **_):
        return [entry]
    monkeypatch.setattr(ledger, "app_orders", orders)
    before = datetime(2026, 11, 23, 20, 59, tzinfo=timezone.utc)       # 15:59 ET
    assert asyncio.run(ledger.app_net_positions(now=before)) == {call: -1, put: 1}
    assert asyncio.run(ledger.app_net_positions(now=ET_CLOSE)) == {}
    assert asyncio.run(ledger.app_net_positions(include_expired=True, now=ET_CLOSE)) == {
        call: -1, put: 1}
    assert ledger.option_expired(call, ET_CLOSE) and not ledger.option_expired(call, before)
    # SPY options are physically settled: never dropped on the date alone.
    assert not ledger.option_expired("SPY261123C00600000", ET_CLOSE)
