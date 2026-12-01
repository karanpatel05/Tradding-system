"""The retired XSP fly is gone: no registry entry, no routes, and leftover XSP rows in an
existing database (strategy_state, xsp_fly_sessions, trades) are tolerated by the
Strategies endpoints and the startup resume loop. No broker or order calls.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_noxsp.db ../.venv/bin/python -m pytest tests/test_iron_fly_no_xsp.py
"""
import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import IronFlySession, StrategyState, TradeRecord
from app.engine.manager import engine_manager
from app.main import _resume_active_workers, app
from app.strategies import registry
from app.strategies.iron_fly import store

XSP = "xsp_iron_fly"
SPY = "spy_iron_fly"
ORPHAN_DAY = date(2026, 11, 20)


async def _orphans():
    """What the live database still holds from the retired XSP fly."""
    async with session_scope() as db:
        db.add(StrategyState(key=XSP, name="XSP 0DTE Iron Fly", ready=True, status="scanning"))
        db.add(IronFlySession(strategy_key=XSP, session_date=ORPHAN_DAY, status="open",
                              mode="alpaca_paper", ticker="XSP", contracts=1,
                              legs=[{"role": "short_call", "symbol": ".XSP261120C600",
                                     "occ": "XSP   261120C00600000", "action": "SELL",
                                     "right": "C", "strike": 600.0, "qty": 1,
                                     "status": "open", "entry_price": 2.0}],
                              fills=[]))
        db.add(TradeRecord(strategy_key=XSP, symbol="XSP261120C00600000", side="sell",
                           quantity=1.0, entry_price=2.0, exit_price=1.5, pnl=50.0,
                           exit_time=datetime.now(timezone.utc), status="closed",
                           transmitted=True))


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A private database, so the orphan rows never reach other tests."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/noxsp.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))

    async def setup():
        await init_db()
        await registry.seed_strategy_state()
        await _orphans()
        await registry.seed_strategy_state()      # a re-seed at boot tolerates them too
    asyncio.run(setup())
    client = TestClient(app)     # no lifespan: no recovery/refresher tasks, no network
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


def test_registry_has_the_spy_fly_and_no_xsp_fly():
    keys = {s.key for s in registry.list_strategies()}
    assert SPY in keys and XSP not in keys
    assert registry.get_strategy(XSP) is None
    assert registry.get_strategy(SPY).params.ticker == "SPY"


def test_xsp_routes_are_gone(client):
    assert client.get(f"/api/strategies/{XSP}/sessions").status_code in (404, 405)
    assert client.post(f"/api/strategies/{XSP}/clear-halt").status_code in (404, 405)
    assert client.get(f"/api/strategies/{XSP}").status_code == 404
    for path in ("/record", "/pnl"):
        assert client.get(f"/api/strategies/{XSP}{path}").status_code == 404


def test_strategy_endpoints_tolerate_orphan_xsp_rows(client):
    r = client.get("/api/strategies")
    assert r.status_code == 200, r.text
    rows = {s["key"]: s for s in r.json()["strategies"]}
    assert XSP not in rows and SPY in rows
    assert rows[SPY]["session_pnl"] == 0.0            # the XSP trade is not the fly's

    r = client.get("/api/strategies/live-positions")
    assert r.status_code == 200, r.text
    snapshots = r.json()["strategies"]
    assert XSP not in snapshots
    assert snapshots[SPY]["positions"] == [] and snapshots[SPY]["closed_positions"] == []

    r = client.get(f"/api/strategies/{SPY}/sessions")
    assert r.status_code == 200, r.text
    assert r.json()["sessions"] == [] and r.json()["halt"] is None
    for path in ("", "/record", "/pnl", "/positions", "/position", "/risk"):
        r = client.get(f"/api/strategies/{SPY}{path}")
        assert r.status_code == 200, (path, r.text)
    assert client.get(f"/api/strategies/{SPY}/record").json()["source"] == "none"
    assert client.get(f"/api/strategies/{SPY}/pnl").json()["total"] in (0, 0.0, None)
    assert client.get("/api/journal/calendar").status_code == 200


@pytest.mark.asyncio
async def test_startup_resume_ignores_the_orphan_xsp_state(client, monkeypatch):
    started = []

    async def capture(key, coroutine):
        started.append(key)
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    await _resume_active_workers()                 # what boot does; must not raise
    assert started == []
    async with session_scope() as db:
        assert (await db.get(StrategyState, XSP)).status == "scanning"     # untouched
        assert (await db.get(StrategyState, SPY)).status == "idle"
    # The orphan open XSP session never blocks or feeds the SPY fly.
    assert not await store.has_unfinished(SPY)
    assert await store.unfinished_before(SPY, date(2026, 12, 1)) == []
    assert await store.recent_sessions(SPY) == []
