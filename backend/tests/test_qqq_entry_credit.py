"""QQQ's side of the P&L cards' net credit: entry_quantity in the session rows, and
the entry_credit hook BACKEND's /api/strategies reads (filled credit x contracts
entered, which stays after the close)."""
import asyncio
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.strategies.qqq_credit_spread import QqqCreditSpreadStrategy, store

KEY = "qqq_credit_spread"
DAY = date(2026, 12, 7)


@pytest.fixture
def strat(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/c.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    yield QqqCreditSpreadStrategy()
    asyncio.run(engine.dispose())


def _session(day, status, **data):
    async def run():
        await store.create_session(KEY, day, status=status, data=data)
    asyncio.run(run())


def test_closed_session_keeps_its_entry_quantity_and_credit(strat):
    """12-07: sold 52 at 0.41, closed - open_qty is 0 but 52 were entered."""
    _session(DAY, "closed", filled_credit=0.41, entry_quantity=52, open_qty=0, quantity=52,
             entry_order={"status": "filled", "fill_price": 0.41})
    assert asyncio.run(strat.entry_credit(DAY)) == {"per_unit": 0.41, "quantity": 52,
                                                    "multiplier": 100}
    row = asyncio.run(strat.status_view())["sessions"][0]
    assert (row["quantity"], row["entry_quantity"], row["filled_credit"]) == (0, 52, 0.41)


@pytest.mark.parametrize("data", [
    {},                                                   # skipped or missed day
    {"filled_credit": None, "entry_quantity": 0},         # no fill
    {"filled_credit": 0.41},                              # sessions before entry_quantity
])
def test_no_filled_entry_gives_none(strat, data):
    _session(DAY, "skipped", **data)
    assert asyncio.run(strat.entry_credit(DAY)) is None


def test_a_fill_without_a_price_is_not_shown_as_the_credit(strat):
    """No fill price from Alpaca: the runner stores the limit as filled_credit. That
    is not what was received, so no credit is reported."""
    _session(DAY, "closed", filled_credit=0.47, limit_credit=0.47, entry_quantity=52,
             filled_credit_source="limit", entry_order={"status": "filled", "fill_price": None})
    assert asyncio.run(strat.entry_credit(DAY)) is None


def test_no_session_gives_none(strat):
    assert asyncio.run(strat.entry_credit(DAY)) is None
