"""GET /api/strategies/<a QQQ spread>/sessions: SM's daily check reads both. Made-up days."""
from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app import main
from app.db.base import init_db, session_scope
from app.db.models import QqqSpreadSession
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

MAIN, EDGE = "qqq_credit_spread", "qqq_range_edge"
SIGNAL = {"right": "P", "short_symbol": "QQQ261221P00498000", "long_symbol": "QQQ261221P00497000",
          "short_strike": 498.0, "long_strike": 497.0}
DAYS = {"held": ("open", None, None, {"signal": SIGNAL, "open_qty": 1, "entry_quantity": 1, "filled_credit": 0.11}),
        "skipped": ("skipped", "the main spread uses 1", None, {}),
        "booked": ("settled", "expired", 10.92, {"signal": SIGNAL, "open_qty": 0, "entry_quantity": 1,
                                                 "filled_credit": 0.11, "fees": 0.08})}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(QqqCreditSpreadStrategy, "daemon_status", lambda self: {"running": False})

    async def wipe():
        await init_db()
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession))
    asyncio.run(wipe())
    yield TestClient(main.app)
    asyncio.run(wipe())


def save(key, what):
    status, reason, pnl, data = DAYS[what]

    async def add():
        async with session_scope() as db:
            db.add(QqqSpreadSession(strategy_key=key, session_date=date(2026, 12, 21), status=status, reason=reason,
                                    realized_pnl=pnl, data=data))
    asyncio.run(add())


def read(client, key):
    r = client.get(f"/api/strategies/{key}/sessions")
    assert r.status_code == 200
    return r.json()


def test_without_a_day_the_list_is_empty(client):
    edge, main_ = read(client, EDGE), read(client, MAIN)
    assert edge["sessions"] == main_["sessions"] == []
    assert "daemon" not in edge and main_["daemon"] == {"running": False}


@pytest.mark.parametrize("what", DAYS)
def test_range_edges_day_reads_like_mains(client, what):
    """The same day saved for either gives the same row, and each sees only its own."""
    save(EDGE, what)
    assert read(client, MAIN)["sessions"] == []
    row, = read(client, EDGE)["sessions"]
    assert (row["session_date"], row["status"], row["realized_pnl"]) == ("2026-12-21", DAYS[what][0], DAYS[what][2])
    save(MAIN, what)
    assert read(client, MAIN)["sessions"] == [row] == read(client, EDGE)["sessions"]


def test_mains_answer_has_the_fields_it_had(client):
    save(MAIN, "booked")
    body = read(client, MAIN)
    assert set(body) == {"execution", "daemon", "sessions"}
    assert {"session_date", "status", "reason", "realized_pnl", "spread", "quantity", "entry_quantity",
            "filled_credit", "exit_debit", "fees", "fees_status", "gross_pnl"} <= set(body["sessions"][0])
