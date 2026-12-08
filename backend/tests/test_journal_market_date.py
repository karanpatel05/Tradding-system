"""The journal and trades-today use the market (New York) date. The UTC date rolls over
at 19:00/20:00 ET, so evening activity used to land on the next day (and the journal's
"today" jumped to tomorrow after 19:00 ET)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.db.base import init_db, session_scope
from app.db.models import LogEntry, TradeRecord
from app.services import strategy_summary
from app.services.journal import get_calendar, get_day_detail

EVENING_UTC = datetime(2026, 12, 9, 0, 30, tzinfo=timezone.utc)    # 19:30 ET on Dec 8
DEC8 = date(2026, 12, 8)


def test_today_et_is_the_new_york_date_in_the_evening():
    assert strategy_summary.today_et(EVENING_UTC) == DEC8
    assert strategy_summary.today_et(datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)) == date(2026, 12, 9)


@pytest.fixture
def evening(monkeypatch):
    real = strategy_summary.today_et
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: real(now or EVENING_UTC))


def test_journal_calendar_default_ends_on_the_market_date(evening):
    import asyncio

    from app.main import app
    asyncio.run(init_db())
    body = TestClient(app).get("/api/journal/calendar").json()
    assert body["end"] == DEC8.isoformat()
    assert body["start"] == (DEC8 - timedelta(days=92)).isoformat()


@pytest.mark.asyncio
async def test_evening_trades_and_logs_land_on_their_market_day():
    await init_db()
    naive_evening = EVENING_UTC.replace(tzinfo=None)                  # stored as naive UTC
    async with session_scope() as s:
        s.add(TradeRecord(strategy_key="evening_t", symbol="ZZEVE", side="buy", quantity=1,
                          entry_price=1.0, exit_price=2.0, pnl=100.0, status="closed",
                          entry_time=naive_evening - timedelta(hours=2), exit_time=naive_evening))
        s.add(LogEntry(ts=naive_evening, level="info", category="system",
                       message="evening marker ZZEVE"))
    days = {d["date"]: d for d in await get_calendar(DEC8 - timedelta(days=1), DEC8 + timedelta(days=1))}
    assert days[DEC8.isoformat()]["realized_pnl"] >= 100.0
    assert "2026-12-09" not in days or days["2026-12-09"]["realized_pnl"] < 100.0
    detail = await get_day_detail(DEC8)
    assert any(t["symbol"] == "ZZEVE" for t in detail["trades"])
    assert any("ZZEVE" in l["message"] for l in detail["logs"])


@pytest.mark.asyncio
async def test_trades_today_counts_on_the_market_date(evening):
    await init_db()
    from app.routers.strategies import _trades_today_count
    async with session_scope() as s:
        s.add(TradeRecord(strategy_key="evening_count", symbol="ZZC", side="buy", quantity=1,
                          entry_price=1.0, status="open",
                          entry_time=EVENING_UTC.replace(tzinfo=None)))
    assert await _trades_today_count("evening_count") == 1
