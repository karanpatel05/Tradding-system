"""After the SPY iron fly's removal (ADR-0013) the live database still holds its rows:
a strategy_state row (possibly with an old active status), a fund_allocations row, SPY
entries in a fund snapshot, settled sessions with confirmed expiry proofs, closed SPY
trades and the halt flag. Every startup, API, kill-switch and recovery path must ignore
them without an error, and the journal must keep showing the past SPY days (the user
chose "Keep them visible")."""
import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import FundAllocation, FundSnapshot, StrategyState, SystemFlag, TradeRecord
from app.services import fund_allocation as fa

SPY = "spy_iron_fly"
DAY = date(2026, 12, 1)
CLOSED = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)
CALL = "SPY261201C00742000"


@pytest.fixture(params=["stopped", "scanning"])
def client(request, tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/left.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))

    async def seed():
        await init_db()
        from app.strategies.iron_fly import store
        async with session_scope() as db:
            db.add(StrategyState(key=SPY, name="SPY 0DTE Iron Fly (archived)", ready=True,
                                 status=request.param))
            db.add(FundAllocation(strategy_key=SPY, percent=40.0))
            db.add(FundAllocation(strategy_key="xsp_iron_fly", percent=30.0))
            db.add(FundAllocation(strategy_key="qqq_credit_spread", percent=30.0))
            db.add(FundSnapshot(session_date=DAY, equity=100000.0, source="scheduled",
                                allocations={SPY: {"percent": 40.0, "fund": 40000.0,
                                                   "position": 8, "unit": "fly",
                                                   "per_unit": 5000.0}}))
            db.add(SystemFlag(key="spy_fly_halt", on=True, reason="old breach"))
            db.add(TradeRecord(strategy_key=SPY, symbol=CALL, side="buy", quantity=1,
                               entry_price=0.5, exit_price=1.5, pnl=100.0, status="closed",
                               entry_time=CLOSED, exit_time=CLOSED, transmitted=True))
        await store.create_session(SPY, DAY, status="settled", ticker="SPY", mode="alpaca_paper",
                                   close_time=CLOSED, legs=[{"symbol": CALL, "role": "wing",
                                                            "occ": CALL, "action": "BUY"}],
                                   reconciliation={"expiry": {"status": "confirmed", "shares": 0,
                                                              "legs": {"wing": {"quantity": 1}}}})
    asyncio.run(seed())
    c = TestClient(app_())
    try:
        yield c
    finally:
        c.close()
        asyncio.run(engine.dispose())


def app_():
    from app.main import app
    return app


def test_startup_never_starts_or_errors_on_the_spy_rows(client, monkeypatch):
    from app.engine.manager import engine_manager
    from app.main import _resume_active_workers
    from app.strategies.registry import seed_strategy_state
    started = []

    async def capture(key, coroutine):
        started.append(key)
        coroutine.close()
    monkeypatch.setattr(engine_manager, "start_worker", capture)
    asyncio.run(seed_strategy_state())
    asyncio.run(_resume_active_workers())
    assert SPY not in started


def test_strategies_and_allocation_ignore_the_spy_rows(client, monkeypatch):
    async def equity():
        return 100000.0
    monkeypatch.setattr(fa, "read_equity", equity)
    fa.reset_equity_cache()
    rows = client.get("/api/strategies").json()["strategies"]
    assert SPY not in {r["key"] for r in rows}
    body = client.get("/api/allocation").json()
    assert {s["key"] for s in body["strategies"]} == {"xsp_iron_fly", "qqq_credit_spread", "qqq_range_edge"}
    put = client.put("/api/allocation", json={"allocations": {"xsp_iron_fly": 50.0,
                                                           "qqq_credit_spread": 50.0}})
    assert put.status_code == 200, put.text
    assert asyncio.run(fa.get_percents())[0] == {"xsp_iron_fly": 50.0, "qqq_credit_spread": 50.0,
                                                       "qqq_range_edge": 0.0}
    snap = asyncio.run(fa.snapshot_for(date(2026, 12, 2)))
    assert set(snap["allocations"]) == {"xsp_iron_fly", "qqq_credit_spread", "qqq_range_edge"}
    fa.reset_equity_cache()


@pytest.mark.usefixtures("armed")
def test_kill_switch_and_recovery_ignore_the_spy_history(client, monkeypatch):
    from app.engine import recovery
    from app.engine.reconciliation import fetch_snapshot
    from app.routers import dashboard
    asyncio.run(dashboard.kill_switch())                     # an earlier press
    assert asyncio.run(fetch_snapshot())["issues"] == []     # Alpaca unconfigured: empty
    assert asyncio.run(recovery.local_open_positions()) == {}


def test_the_journal_keeps_the_past_spy_days(client):
    days = client.get("/api/journal/calendar",
                      params={"start": "2026-12-01", "end": "2026-12-01"}).json()
    rows = days if isinstance(days, list) else days.get("days", days)
    day = next(d for d in rows if d["date"] == "2026-12-01")
    assert day["realized_pnl"] == 100.0 and day["closed_count"] == 1
    detail = client.get("/api/journal/day/2026-12-01").json()
    assert [t["symbol"] for t in detail["trades"]] == [CALL]
