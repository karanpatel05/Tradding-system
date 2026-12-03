"""GET/PUT /api/allocation."""
import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import FundSnapshot, LogEntry, StrategyState
from app.main import app
from app.services import fund_allocation as fa
from app.services import market
from app.services.strategy_summary import today_et

SPY, XSP, QQQ = "spy_iron_fly", "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/api.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(market, "regular_session_close",
                        lambda d: datetime.combine(d, market.REGULAR_CLOSE, market.ET))
    asyncio.run(init_db())
    fa.reset_equity_cache()
    yield
    fa.reset_equity_cache()
    asyncio.run(engine.dispose())


def _equity(monkeypatch, value):
    async def read():
        return value
    monkeypatch.setattr(fa, "read_equity", read)


def _client():
    return TestClient(app)


def _by_key(body):
    return {s["key"]: s for s in body["strategies"]}


def test_get_default(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    r = _client().get("/api/allocation")
    assert r.status_code == 200
    body = r.json()
    assert body["saved"] is False and body["equity_available"] is True
    assert body["equity"] == 100000.0 and body["total_percent"] == 100.0
    s = _by_key(body)
    # Three listed strategies, nothing saved: thirds that total exactly 100.
    assert s[SPY]["percent"] == 33.33 and s[QQQ]["percent"] == 33.33
    assert s[XSP]["percent"] == 33.34
    assert s[SPY]["fund_now"] == 33330.0 and s[SPY]["position_now"] == 6
    assert s[XSP]["fund_now"] == 33340.0 and s[XSP]["position_now"] == 6
    assert s[QQQ]["position_now"] == 33
    assert s[SPY]["unit"] == "fly" and s[SPY]["per_unit"] == 5000.0
    assert s[XSP]["unit"] == "fly" and s[XSP]["per_unit"] == 5000.0
    assert s[XSP]["name"] == "XSP 0DTE Iron Fly"
    assert s[SPY]["name"] and body["today"] is None and body["next_snapshot_at"]
    assert body["as_of"]


def test_get_equity_down(db, monkeypatch):
    _equity(monkeypatch, None)
    body = _client().get("/api/allocation").json()
    assert body["equity_available"] is False and body["equity"] is None
    for s in body["strategies"]:
        assert s["fund_now"] is None and s["position_now"] is None
        assert s["percent"] in (33.33, 33.34)
    assert body["total_percent"] == 100.0


def test_put_validates(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    c = _client()
    r = c.put("/api/allocation", json={"allocations": {SPY: 60, XSP: 0, QQQ: 30}})
    assert r.status_code == 422 and "90.00" in str(r.json()["detail"])
    r = c.put("/api/allocation", json={"allocations": {SPY: 60, XSP: 0, QQQ: 30, "nope": 10}})
    assert r.status_code == 422
    r = c.put("/api/allocation", json={"allocations": {SPY: 60, QQQ: 40}})
    assert r.status_code == 422 and "xsp_iron_fly" in str(r.json()["detail"])
    r = c.put("/api/allocation", json={"allocations": {SPY: 60, XSP: 0, QQQ: 40}})
    assert r.status_code == 200
    body = r.json()
    assert body["saved"] is True and body["applies_from"] == "next snapshot"
    assert _by_key(body)[SPY]["percent"] == 60.0
    # The handover the operator makes: SPY 0%, XSP 50%, QQQ 50%.
    r = c.put("/api/allocation", json={"allocations": {SPY: 0, XSP: 50, QQQ: 50}})
    assert r.status_code == 200
    s = _by_key(r.json())
    assert (s[SPY]["position_now"], s[XSP]["position_now"], s[XSP]["fund_now"]) == (0, 10, 50000.0)


def test_put_writes_journal(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    assert _client().put("/api/allocation",
                         json={"allocations": {SPY: 60, XSP: 0, QQQ: 40}}).status_code == 200

    async def logs():
        async with session_scope() as s:
            return [r.message for r in (await s.execute(
                select(LogEntry).where(LogEntry.category == "action"))).scalars()]
    msgs = asyncio.run(logs())
    assert any("Fund allocation updated" in m and "60%" in m and "40%" in m for m in msgs)


def test_put_does_not_touch_capital_allocation(db, monkeypatch):
    _equity(monkeypatch, 100000.0)

    async def seed():
        async with session_scope() as s:
            s.add(StrategyState(key=QQQ, name="QQQ", capital_allocation=1234.0))

    async def read():
        async with session_scope() as s:
            return (await s.get(StrategyState, QQQ)).capital_allocation
    asyncio.run(seed())
    assert _client().put("/api/allocation",
                         json={"allocations": {SPY: 70, XSP: 0, QQQ: 30}}).status_code == 200
    assert asyncio.run(read()) == 1234.0


def test_today_snapshot_in_get(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    day = today_et()
    asyncio.run(fa.snapshot_for(day))
    _equity(monkeypatch, 90000.0)
    body = _client().get("/api/allocation").json()
    assert body["today"]["equity"] == 100000.0


def test_today_taken_at_carries_utc_offset(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    stored = datetime(2026, 12, 3, 0, 53, 16, tzinfo=timezone.utc)

    async def add():
        async with session_scope() as s:
            s.add(FundSnapshot(session_date=today_et(), equity=1.0, allocations={},
                               taken_at=stored, source="scheduled"))
    asyncio.run(add())
    raw = _client().get("/api/allocation").json()["today"]["taken_at"]
    assert raw.endswith("+00:00") or raw.endswith("Z")
    assert datetime.fromisoformat(raw.replace("Z", "+00:00")) == stored


def test_get_never_creates_snapshot(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    assert _client().get("/api/allocation").json()["today"] is None
    assert asyncio.run(fa.today_snapshot(today_et())) is None


def test_host_guard_applies(db):
    r = _client().get("/api/allocation", headers={"Host": "evil.example"})
    assert r.status_code == 400
