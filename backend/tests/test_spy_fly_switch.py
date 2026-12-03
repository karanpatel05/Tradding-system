"""Strategy migration and HTTP controls, with no broker or order submissions."""
import asyncio
from datetime import date

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import StrategyState
from app.engine.manager import engine_manager
from app.main import app, _resume_active_workers
from app.strategies.registry import get_strategy, seed_strategy_state
from app.strategies.iron_fly import store


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/switch.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(init_db())
    asyncio.run(seed_strategy_state())
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


def test_xsp_is_live_and_spy_is_archived(client):
    rows = {r["key"]: r for r in client.get("/api/strategies").json()["strategies"]}
    assert rows["spy_iron_fly"]["universe"] == ["SPY"]
    assert rows["spy_iron_fly"]["archived"]
    assert rows["spy_iron_fly"]["name"] == "SPY 0DTE Iron Fly (archived)"
    assert rows["xsp_iron_fly"]["universe"] == ["XSP"]
    assert not rows["xsp_iron_fly"]["archived"]
    assert client.get("/api/strategies/xsp_iron_fly/sessions").status_code == 200
    assert client.get("/api/strategies/spy_iron_fly/sessions").status_code == 200
    xsp = get_strategy("xsp_iron_fly").build_runner()
    assert xsp.p.ticker == "XSP" and xsp.key == "xsp_iron_fly" and not xsp.physical_delivery
    assert not xsp.p.close_before_settlement and xsp.p.broker_stops
    assert not xsp.p.stop_close_market
    spy = get_strategy("spy_iron_fly").build_runner()
    assert spy.p.ticker == "SPY" and spy.key == "spy_iron_fly"
    assert not spy.p.close_before_settlement


@pytest.mark.asyncio
async def test_boot_finishes_an_exiting_fly_only_while_it_has_open_sessions(monkeypatch, client):
    started = []
    async def capture(key, coroutine):
        started.append((key, coroutine.cr_code.co_name))
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    async with session_scope() as s:
        (await s.get(StrategyState, "spy_iron_fly")).status = "exiting"
    await _resume_active_workers()
    assert not started
    async with session_scope() as s:
        assert (await s.get(StrategyState, "spy_iron_fly")).status == "stopped"
        (await s.get(StrategyState, "spy_iron_fly")).status = "exiting"
    await store.create_session("spy_iron_fly", date(2025, 11, 26), status="expiry_pending",
                               ticker="SPY")
    await _resume_active_workers()
    assert started == [("spy_iron_fly", "manage_existing")]
    async with session_scope() as s:
        assert (await s.get(StrategyState, "spy_iron_fly")).status == "exiting"
