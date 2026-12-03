"""The SPY iron fly is archived (XSP replaced it): it never opens a new fly, boot only
finishes its unfinished sessions, and its physically settled leftovers (broker expiry
evidence, delivered shares) keep being reconciled. No broker or order calls.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_spy_arch.db ../.venv/bin/python -m pytest tests/test_spy_archived.py
"""
import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import StrategyState
from app.engine.manager import engine_manager
from app.main import _resume_active_workers
from app.strategies.iron_fly import spy_settlement, store
from app.strategies.registry import get_strategy, seed_strategy_state

SPY = "spy_iron_fly"
REASON = "SPY is archived. The iron fly trades XSP."


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/arch.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(init_db())
    asyncio.run(seed_strategy_state())
    yield
    asyncio.run(engine.dispose())


def test_spy_is_archived_and_cannot_be_activated():
    spy = get_strategy(SPY)
    assert spy.archived and spy.managed_exit
    assert spy.name == "SPY 0DTE Iron Fly (archived)"
    assert spy.activation_block_reason() == REASON
    assert "XSP" in spy.description and spy.params.ticker == "SPY"
    assert asyncio.run(spy._entries_paused()) is True       # the runner can never enter


def test_run_live_only_manages_existing_sessions(monkeypatch):
    spy = get_strategy(SPY)
    calls = []

    class Runner:
        async def run_forever(self, **kw):
            calls.append(kw)

    async def finish():
        calls.append("finish_pause")
    monkeypatch.setattr(spy, "build_runner", lambda: Runner())
    monkeypatch.setattr(spy, "_finish_pause", finish)
    asyncio.run(spy.run_live())
    assert calls == [{"manage_only": True}, "finish_pause"]


async def _boot_with(status: str, *, unfinished: bool, monkeypatch) -> tuple[list, str]:
    started = []

    async def capture(key, coroutine):
        started.append((key, coroutine.cr_code.co_name))
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    async with session_scope() as s:
        (await s.get(StrategyState, SPY)).status = status
    if unfinished:
        await store.create_session(SPY, date(2026, 11, 27), status="expiry_pending",
                                   ticker="SPY", mode="alpaca_paper")
    await seed_strategy_state()            # what boot does first
    await _resume_active_workers()
    async with session_scope() as s:
        return started, (await s.get(StrategyState, SPY)).status


@pytest.mark.parametrize("status", ["scanning", "active", "paused", "exiting"])
def test_boot_stops_archived_spy_with_nothing_open(db, monkeypatch, status):
    started, after = asyncio.run(_boot_with(status, unfinished=False, monkeypatch=monkeypatch))
    assert started == [] and after == "stopped"


@pytest.mark.parametrize("status", ["scanning", "active", "paused", "exiting"])
def test_boot_finishes_archived_spy_leftovers_only(db, monkeypatch, status):
    started, after = asyncio.run(_boot_with(status, unfinished=True, monkeypatch=monkeypatch))
    assert started == [(SPY, "manage_existing")] and after == "exiting"


def test_stopped_monitor_still_reconciles_archived_spy_expiry(db, monkeypatch):
    """monitor_stopped_spy_expiries (runs whenever the SPY worker isn't running) still
    reconciles an archived SPY's expiry_pending session."""
    seen, sleeps = [], []

    async def reconcile(session):
        seen.append((session["session_date"], session["status"]))
        return session

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    async def go():
        await store.create_session(SPY, date(2026, 11, 27), status="expiry_pending",
                                   ticker="SPY", mode="alpaca_paper",
                                   close_time=datetime(2026, 11, 27, 18, tzinfo=timezone.utc))
        with pytest.raises(asyncio.CancelledError):
            await spy_settlement.monitor_stopped_spy_expiries()
    monkeypatch.setattr(engine_manager, "is_running", lambda key: False)
    monkeypatch.setattr(spy_settlement, "reconcile_session_expiry", reconcile)
    monkeypatch.setattr(spy_settlement.asyncio, "sleep", fake_sleep)
    assert get_strategy(SPY).archived
    asyncio.run(go())
    assert seen == [(date(2026, 11, 27), "expiry_pending")]
