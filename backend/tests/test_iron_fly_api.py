"""SPY iron fly wiring: Strategies-tab routes for its key, kill switch keeps it
stopped across a restart, live-wiring construction, and bounded feed lookups.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_fly_api.db ../.venv/bin/python -m pytest tests/test_iron_fly_api.py
"""
from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient

KEY = "xsp_iron_fly"
FLY = "xsp_iron_fly"        # the registered fly: routes, halt, kill switch


@pytest.fixture(autouse=True)
def _leave_no_fly_sessions():
    """This file's rows must not reach other files: the XSP replay test uses the same key
    and dates, and a leftover "settled" row makes it skip its day (test order, 12-25)."""
    yield

    async def clean():
        from sqlalchemy import delete

        from app.db.base import init_db, session_scope
        from app.db.models import IronFlySession
        await init_db()
        async with session_scope() as s:
            await s.execute(delete(IronFlySession).where(IronFlySession.strategy_key == KEY))
    asyncio.run(clean())


@pytest.fixture
def client():
    from app.db.base import init_db
    from app.main import app
    from app.strategies.registry import seed_strategy_state

    async def setup():
        await init_db()
        await seed_strategy_state()
    asyncio.run(setup())
    return TestClient(app)     # no lifespan: no recovery/refresher tasks, no network


def test_strategies_routes_for_the_fly_never_500(client, monkeypatch, tmp_path):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))   # empty cache
    for path in ("", f"/{FLY}", f"/{FLY}/position", f"/{FLY}/positions", f"/{FLY}/risk",
                 f"/{FLY}/backtest/last"):
        r = client.get(f"/api/strategies{path}")
        assert r.status_code == 200, (path, r.text)
    assert client.get(f"/api/strategies/{FLY}").json()["overview"]["ready"] is True
    flags = {s["key"]: s["has_backtest_reports"]
             for s in client.get("/api/strategies").json()["strategies"]}
    # QQQ has a bundled history even when the writable cache is empty.
    assert {key for key, present in flags.items() if present} == {"qqq_credit_spread"}
    # The SPY iron fly is removed from the app (ADR-0013).
    assert "spy_iron_fly" not in flags                  # SPY removed (ADR-0013)
    assert client.get("/api/strategies/spy_iron_fly").status_code == 404
    assert client.get("/api/strategies/spy_iron_fly/sessions").status_code == 404


def test_sessions_view_and_clear_halt(client):
    from app.strategies.iron_fly import store
    asyncio.run(store.set_halt("test breach", key=FLY))
    r = client.get(f"/api/strategies/{FLY}/sessions")
    assert r.status_code == 200 and r.json()["halt"] == "test breach"
    r = client.post(f"/api/strategies/{FLY}/clear-halt")
    assert r.json() == {"cleared": True}
    assert asyncio.run(store.halt_reason(key=FLY)) is None


def test_kill_switch_keeps_strategy_stopped_after_restart(client, armed, monkeypatch):
    from app import main
    from app.db.base import session_scope
    from app.db.models import StrategyState
    from app.engine.manager import engine_manager
    from app.routers import dashboard

    async def set_scanning():
        async with session_scope() as s:
            (await s.get(StrategyState, FLY)).status = "scanning"
    asyncio.run(set_scanning())

    async def flat():
        return "flat"
    monkeypatch.setattr(dashboard, "flatten_all", flat)
    out = asyncio.run(dashboard.kill_switch())               # an earlier press
    assert FLY in out["strategies_stopped"]

    started = []

    async def fake_start(wid, coro):
        coro.close()
        started.append(wid)
    monkeypatch.setattr(engine_manager, "start_worker", fake_start)
    asyncio.run(main._resume_active_workers())     # what boot does
    assert FLY not in started


def test_build_runner_wires_alpaca_executor_and_live_feed():
    from app.strategies.iron_fly import XspIronFlyStrategy
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor
    from app.strategies.iron_fly.feed import TastytradeFeed
    from app.strategies.iron_fly.params import IronFlyParams
    from app.strategies.iron_fly.runner import RealClock
    r = XspIronFlyStrategy(IronFlyParams()).build_runner()
    assert isinstance(r.ex, AlpacaFlyExecutor) and isinstance(r.feed, TastytradeFeed)
    assert isinstance(r.clock, RealClock) and r.p.mode == "alpaca_paper"
    assert r.key == KEY and r.p.ticker == "XSP"


def test_build_runner_wires_fund_fn(monkeypatch):
    from app.services import fund_allocation
    from app.strategies.iron_fly import XspIronFlyStrategy
    from app.strategies.iron_fly.params import IronFlyParams
    calls = []

    async def stub(key, day):
        calls.append((key, day))
        return "stub"
    monkeypatch.setattr(fund_allocation, "fund_sizing", stub)
    r = XspIronFlyStrategy(IronFlyParams()).build_runner()
    d = date(2026, 11, 20)
    assert r.fund_fn is not None and asyncio.run(r.fund_fn(d)) == "stub"
    assert calls == [(KEY, d)]


def test_feed_lookups_time_out_instead_of_stalling(monkeypatch):
    """A slow option chain fetch must not stall the strategy loop: it is a miss,
    retried later, not a hang."""
    import time as _time

    import tastytrade.instruments as ti

    import app.tastytrade.session as ts
    from app.strategies.iron_fly import feed as feed_mod
    from app.strategies.iron_fly.feed import TastytradeFeed

    async def hang(*a, **k):
        await asyncio.sleep(3600)

    async def sess():
        return object()
    monkeypatch.setattr(feed_mod, "LOOKUP_TIMEOUT", 0.05)
    monkeypatch.setattr(ti, "get_option_chain", hang)
    monkeypatch.setattr(ts, "get_tt_session", sess)
    f = TastytradeFeed()
    d = date(2026, 11, 20)
    t0 = _time.monotonic()
    assert asyncio.run(f.contracts("XSP", d)) is None       # a miss, not cached
    assert ("XSP", d) not in f._contracts
    assert _time.monotonic() - t0 < 2.0


def test_sizing_equity_is_starting_equity_plus_realized_pnl():
    from datetime import date as _date

    from app.db.base import init_db, session_scope
    from app.db.models import IronFlySession
    from app.strategies.iron_fly import XspIronFlyStrategy, store
    from app.strategies.iron_fly.params import IronFlyParams
    from sqlalchemy import delete

    async def go():
        await init_db()
        async with session_scope() as s:
            await s.execute(delete(IronFlySession).where(IronFlySession.strategy_key == KEY))
        await store.create_session(KEY, _date(2026, 11, 23), status="settled", realized_pnl=1442.0,
                                   mode="alpaca_paper")
        await store.create_session(KEY, _date(2026, 11, 24), status="settled", realized_pnl=-339.5,
                                   mode="alpaca_paper")
        await store.create_session(KEY, _date(2026, 11, 25), status="killed",
                                   mode="alpaca_paper")                       # unknown: 0
        await store.create_session(KEY, _date(2026, 11, 20), status="settled", realized_pnl=999.0,
                                   mode="sim")              # old simulator: not equity
        strat = XspIronFlyStrategy(IronFlyParams(starting_equity=5000, capital_per_fly=5000))
        view = await strat.status_view()
        return await strat._equity(), view["equity"], view["capital_per_fly"]
    eq, shown, per_fly = asyncio.run(go())
    assert eq == pytest.approx(5000 + 1442 - 339.5) and shown == pytest.approx(6102.5)
    assert per_fly == 5000           # the Strategies page shows how many flies this equity buys


def test_status_view_says_which_account_and_that_live_sizing_is_the_fund_snapshot(monkeypatch):
    """PM pre-open check (12-24): on the LIVE account the view showed mode "alpaca_paper"
    and equity $5,000 (the legacy starting_equity + realized P&L of a fresh DB). The view
    now names the account and carries the fund-snapshot sizing live actually uses; the
    legacy equity stays for reference, labelled as not used for sizing."""
    import asyncio

    from app.broker import account_mode
    from app.strategies.iron_fly.params import IronFlyParams
    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    monkeypatch.setattr(account_mode, "mode", lambda: "live")
    monkeypatch.setattr(account_mode, "account_label", lambda: "Alpaca LIVE")
    strat = XspIronFlyStrategy(IronFlyParams())

    async def fake_sizing(state):
        return {"method": "fund_allocation", "amount": 0.0, "units": 0}
    monkeypatch.setattr(strat, "sizing", fake_sizing)

    async def go():
        from app.db.base import init_db
        await init_db()
        return await strat.status_view()
    view = asyncio.run(go())
    assert view["mode"] == "alpaca_paper"                       # the executor kind
    assert (view["account"], view["account_label"]) == ("live", "Alpaca LIVE")
    assert view["sizing"]["method"] == "fund_allocation"
    assert "not used for sizing" in view["equity_basis"]


def test_status_view_survives_a_failing_sizing_preview(monkeypatch):
    import asyncio

    from app.strategies.iron_fly.params import IronFlyParams
    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    strat = XspIronFlyStrategy(IronFlyParams())

    async def boom(state):
        raise ConnectionError("alpaca down")
    monkeypatch.setattr(strat, "sizing", boom)

    async def go():
        from app.db.base import init_db
        await init_db()
        return await strat.status_view()
    view = asyncio.run(go())
    assert view["sizing"] is None and view["account"] in ("paper", "live")
