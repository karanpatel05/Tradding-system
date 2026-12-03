"""The XSP fly is listed again (it was retired in PR #26). An existing database still
holds rows from before its removal (strategy_state, xsp_fly_sessions, trades). They are
XSP's history again, never the SPY fly's, and the first boot of this code never
auto-starts XSP from a persisted status: the operator turns it on. No broker or order
calls.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_relist.db ../.venv/bin/python -m pytest tests/test_xsp_fly_relisted.py
"""
import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import IronFlySession, StrategyState, SystemFlag, TradeRecord
from app.engine.manager import engine_manager
from app.main import _resume_active_workers, app
from app.strategies import registry
from app.strategies.iron_fly import store

XSP = "xsp_iron_fly"
SPY = "spy_iron_fly"
ORPHAN_DAY = date(2026, 11, 20)


async def _orphans():
    """What the live database may still hold from the retired XSP fly."""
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
    """A private database, so the orphan rows never reach other tests. The orphans are
    there BEFORE the first boot of this code (as in the live database)."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/relist.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))

    async def setup():
        await init_db()
        await _orphans()
        await registry.seed_strategy_state()      # the first boot with XSP listed again
        await registry.seed_strategy_state()      # a re-seed at a later boot is harmless
    asyncio.run(setup())
    client = TestClient(app)     # no lifespan: no recovery/refresher tasks, no network
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


def test_registry_lists_the_spy_and_xsp_flies():
    keys = {s.key for s in registry.list_strategies()}
    assert {SPY, XSP} <= keys
    assert registry.get_strategy(SPY).params.ticker == "SPY"
    assert registry.get_strategy(XSP).params.ticker == "XSP"


def test_xsp_routes_exist(client):
    r = client.get(f"/api/strategies/{XSP}/sessions")
    assert r.status_code == 200, r.text
    assert [s["session_date"] for s in r.json()["sessions"]] == [ORPHAN_DAY.isoformat()]
    assert client.post(f"/api/strategies/{XSP}/clear-halt").json() == {"cleared": False}
    for path in ("", "/record", "/pnl", "/positions", "/position", "/risk"):
        r = client.get(f"/api/strategies/{XSP}{path}")
        assert r.status_code == 200, (path, r.text)


def test_strategy_endpoints_keep_the_old_xsp_rows_off_the_spy_fly(client):
    r = client.get("/api/strategies")
    assert r.status_code == 200, r.text
    rows = {s["key"]: s for s in r.json()["strategies"]}
    assert XSP in rows and SPY in rows
    assert rows[SPY]["session_pnl"] == 0.0            # the XSP trade is not the SPY fly's

    r = client.get("/api/strategies/live-positions")
    assert r.status_code == 200, r.text
    snapshots = r.json()["strategies"]
    assert snapshots[SPY]["positions"] == [] and snapshots[SPY]["closed_positions"] == []
    assert snapshots[XSP]["positions"] == []          # the 2026-11-20 leg is past expiry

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
async def test_first_boot_never_auto_starts_xsp_from_an_old_status(client, monkeypatch):
    started = []

    async def capture(key, coroutine):
        started.append(key)
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    await _resume_active_workers()                 # what boot does; must not raise
    assert started == []
    async with session_scope() as db:
        assert (await db.get(StrategyState, XSP)).status == "idle"     # was "scanning"
        assert (await db.get(StrategyState, SPY)).status == "idle"
        flag = await db.get(SystemFlag, registry.XSP_RELIST_FLAG)
        assert flag is not None and "'scanning'" in flag.reason
    # The old open XSP session never blocks or feeds the SPY fly.
    assert not await store.has_unfinished(SPY)
    assert await store.unfinished_before(SPY, date(2026, 12, 1)) == []
    assert await store.recent_sessions(SPY) == []
    assert await store.has_unfinished(XSP)        # XSP books it once the operator starts XSP


@pytest.mark.asyncio
async def test_the_reset_runs_once_then_xsp_resumes_like_any_strategy(client, monkeypatch):
    """Once the operator has turned XSP on, later boots resume it normally."""
    started = []

    async def capture(key, coroutine):
        started.append(key)
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    async with session_scope() as db:
        (await db.get(StrategyState, XSP)).status = "scanning"        # operator: start XSP
    await registry.seed_strategy_state()                               # a later boot
    await _resume_active_workers()
    assert started == [XSP]
    async with session_scope() as db:
        assert (await db.get(StrategyState, XSP)).status == "scanning"
