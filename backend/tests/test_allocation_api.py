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

# XSP is archived: the listed strategies are XSP and QQQ.
XSP, QQQ = "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture(autouse=True)
def _two_strategies(monkeypatch):
    """The split between two strategies. Range-edge, 0% until the user gives it a share, has its
    own tests (test_qqq_strategy_list, test_range_edge_strategy)."""
    monkeypatch.delitem(fa.UNIT_CAPITAL, "qqq_range_edge")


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
    assert set(s) == {XSP, QQQ}                               # archived SPY is not listed
    assert s[XSP]["percent"] == 50.0 and s[QQQ]["percent"] == 50.0
    assert s[XSP]["fund_now"] == 50000.0 and s[XSP]["position_now"] == 16
    assert s[QQQ]["position_now"] == 50
    assert s[XSP]["unit"] == "fly" and s[XSP]["per_unit"] == 3000.0
    assert s[XSP]["name"] == "XSP 0DTE Iron Fly" and body["today"] is None and body["next_snapshot_at"]
    assert body["as_of"]


def test_get_equity_down(db, monkeypatch):
    _equity(monkeypatch, None)
    body = _client().get("/api/allocation").json()
    assert body["equity_available"] is False and body["equity"] is None
    for s in body["strategies"]:
        assert s["fund_now"] is None and s["position_now"] is None
        assert s["percent"] == 50.0


def test_put_validates(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    c = _client()
    r = c.put("/api/allocation", json={"allocations": {XSP: 60, QQQ: 30}})
    assert r.status_code == 422 and "90.00" in str(r.json()["detail"])
    r = c.put("/api/allocation", json={"allocations": {XSP: 60, QQQ: 30, "nope": 10}})
    assert r.status_code == 422
    r = c.put("/api/allocation", json={"allocations": {XSP: 60, QQQ: 40, "spy_iron_fly": 0}})
    assert r.status_code == 422 and "spy_iron_fly" in str(r.json()["detail"])   # archived
    r = c.put("/api/allocation", json={"allocations": {XSP: 60, QQQ: 40}})
    assert r.status_code == 200
    body = r.json()
    assert body["saved"] is True and body["applies_from"] == "next snapshot"
    assert _by_key(body)[XSP]["percent"] == 60.0


def test_put_writes_journal(db, monkeypatch):
    _equity(monkeypatch, 100000.0)
    assert _client().put("/api/allocation", json={"allocations": {XSP: 60, QQQ: 40}}).status_code == 200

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
    assert _client().put("/api/allocation", json={"allocations": {XSP: 70, QQQ: 30}}).status_code == 200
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


def test_rows_carry_the_minimum_rule_and_the_live_cap(db, monkeypatch):
    """$1,600 at 50/50 = $800 each: both below a unit, so 1 by the minimum rule. The row
    also gives the live cap and the capped quantity, so the UI doesn't redo the math."""
    from app.broker import account_mode
    _equity(monkeypatch, 1600.0)
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key, saved=None: None)
    s = _by_key(_client().get("/api/allocation").json())
    assert (s[QQQ]["position_now"], s[QQQ]["min_rule"], s[QQQ]["cap"],
            s[QQQ]["position_capped"]) == (1, True, None, 1)
    assert (s[XSP]["position_now"], s[XSP]["min_rule"]) == (1, True)


def test_rows_apply_the_live_cap(db, monkeypatch):
    from app.broker import account_mode
    _equity(monkeypatch, 100000.0)
    monkeypatch.setattr(account_mode, "strategy_cap", lambda key, saved=None: {QQQ: 1, XSP: 0}[key])
    s = _by_key(_client().get("/api/allocation").json())
    assert (s[QQQ]["position_now"], s[QQQ]["min_rule"], s[QQQ]["cap"],
            s[QQQ]["position_capped"]) == (50, False, 1, 1)
    assert (s[XSP]["position_now"], s[XSP]["cap"], s[XSP]["position_capped"]) == (16, 0, 0)
