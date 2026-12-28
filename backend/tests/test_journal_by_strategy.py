"""The Journal's per-strategy daily P&L: /api/journal/calendar days[].by_strategy and
/api/journal/day/{d}.by_strategy, net of fees, provisional marked, summing to the day."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import delete

from app.services import journal

D1 = date(2025, 3, 3)          # a range no other test uses
D2 = date(2025, 3, 4)
T1 = datetime(2025, 3, 3, 20, 0, tzinfo=timezone.utc)
T2 = datetime(2025, 3, 4, 20, 0, tzinfo=timezone.utc)


async def _wipe():
    from app.db.base import session_scope
    from app.db.models import StrategyFeeActual, TradeRecord
    async with session_scope() as s:
        await s.execute(delete(TradeRecord).where(TradeRecord.symbol.like("JBS%")))
        await s.execute(delete(StrategyFeeActual).where(StrategyFeeActual.day.in_([D1, D2])))


@pytest.fixture(autouse=True)
def rows(monkeypatch):
    from app.db.base import init_db, session_scope
    from app.db.models import StrategyFeeActual, TradeRecord
    asyncio.run(init_db())
    asyncio.run(_wipe())

    async def seed():
        async with session_scope() as s:
            for key, sym, pnl in (("xsp_iron_fly", "JBS1", 120.0),
                                  ("xsp_iron_fly", "JBS2", -20.0),
                                  ("qqq_credit_spread", "JBS3", 35.5),
                                  ("retired_thing", "JBS4", 10.0)):
                s.add(TradeRecord(strategy_key=key, symbol=sym, side="sell", quantity=1,
                                  pnl=pnl, exit_time=T1, status="closed"))
            s.add(TradeRecord(strategy_key="xsp_iron_fly", symbol="JBS5", side="sell",
                              quantity=1, entry_time=T1, status="open"))
            # booked fees on D1: XSP's actual was $2 above the estimate
            s.add(StrategyFeeActual(strategy_key="xsp_iron_fly", day=D1, estimated=5.0,
                                    actual=7.0, status="complete"))
    asyncio.run(seed())

    async def provisional(start, end):
        return {D2: {"qqq_credit_spread": -310.0}} if start <= D2 <= end else {}
    monkeypatch.setattr(journal, "_provisional", provisional)
    yield
    asyncio.run(_wipe())


def _rows_by_key(rows):
    return {r["key"]: r for r in rows}


def test_the_calendar_splits_each_day_by_strategy():
    days = {d["date"]: d for d in asyncio.run(journal.get_calendar(D1, D2))}
    d1 = days["2025-03-03"]
    rows = _rows_by_key(d1["by_strategy"])
    assert set(rows) == {"xsp_iron_fly", "qqq_credit_spread", "unattributed"}
    assert rows["xsp_iron_fly"]["pnl"] == 98.0           # 120 - 20 - the $2 fee true-up
    assert rows["qqq_credit_spread"]["pnl"] == 35.5
    assert rows["unattributed"]["pnl"] == 10.0 and rows["unattributed"]["name"] == "Other"
    assert all(r["status"] == "settled" for r in d1["by_strategy"])
    assert round(sum(r["pnl"] for r in d1["by_strategy"]), 2) == d1["realized_pnl"]
    assert rows["xsp_iron_fly"]["name"]                   # the strategy's own name


def test_a_provisional_day_is_marked():
    days = {d["date"]: d for d in asyncio.run(journal.get_calendar(D1, D2))}
    d2 = days["2025-03-04"]
    assert d2["by_strategy"] == [{"key": "qqq_credit_spread",
                                  "name": d2["by_strategy"][0]["name"], "pnl": -310.0,
                                  "status": "provisional", "provisional_pnl": -310.0,
                                  "fees": 0.0, "fees_status": "estimated", "gross": -310.0,
                                  "unpriced_count": 0}]
    assert d2["realized_pnl"] == -310.0


def test_the_day_detail_has_the_same_split():
    detail = asyncio.run(journal.get_day_detail(D1))
    cal = {d["date"]: d for d in asyncio.run(journal.get_calendar(D1, D1))}["2025-03-03"]
    assert detail["by_strategy"] == cal["by_strategy"]
    assert round(sum(r["pnl"] for r in detail["by_strategy"]), 2) == detail["realized_pnl"]


def test_an_open_trade_adds_no_row():
    """Only closed P&L counts: a strategy with only an open trade that day is left out."""
    from app.db.base import session_scope
    from app.db.models import TradeRecord

    async def only_open():
        async with session_scope() as s:
            s.add(TradeRecord(strategy_key="qqq_credit_spread", symbol="JBS6", side="sell",
                              quantity=1, entry_time=datetime(2025, 3, 5, 15, 0,
                                                              tzinfo=timezone.utc),
                              status="open"))
        return await journal.get_day_detail(date(2025, 3, 5))
    assert asyncio.run(only_open())["by_strategy"] == []


def test_the_api_carries_it(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    cal = c.get("/api/journal/calendar", params={"start": "2025-03-03",
                                                 "end": "2025-03-04"}).json()
    assert all("by_strategy" in d for d in cal["days"])
    assert "by_strategy" in c.get("/api/journal/day/2025-03-03").json()
