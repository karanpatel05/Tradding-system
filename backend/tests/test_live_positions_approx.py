"""Open P&L with an unquoted leg (approximate for a long, unknown for a short) and the
duplicate-record warning on the QQQ ledger."""
import asyncio
from datetime import date, datetime, time, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.models import TradeRecord
from app.services import strategy_positions
from app.services.strategy_summary import ET
from app.strategies.qqq_credit_spread import store as spread_store

QQQ = "qqq_credit_spread"
URL = "/api/strategies/live-positions"
TODAY = date(2026, 11, 30)
SHORT = f"QQQ{TODAY:%y%m%d}P00640000"
LONG = f"QQQ{TODAY:%y%m%d}P00639000"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(TODAY, time(11, 0), ET))
    monkeypatch.setattr(strategy_positions, "_last_marks", {})
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/approx.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    client = TestClient(app)  # No lifespan: engine workers stay stopped.
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


def _quotes(monkeypatch, prices: dict):
    async def marks(symbols):
        return {s: prices[s] for s in symbols if prices.get(s) is not None}
    monkeypatch.setattr(strategy_positions, "_marks", marks)


async def _open_spread(qty=2, short_px=1.30, long_px=0.90):
    opened = datetime.combine(TODAY, time(15), timezone.utc)
    ids = await spread_store.open_leg_trades(QQQ, SHORT, LONG, qty, short_px, long_px, opened)
    await spread_store.create_session(QQQ, TODAY, status="open", data={
        "trade_ids": ids, "entry_quantity": qty, "open_qty": qty, "filled_credit": .40})
    return ids


def _qqq(client):
    return client.get(URL).json()["strategies"][QQQ]


def _leg(snapshot, symbol):
    return next(p for p in snapshot["positions"] if p["symbol"] == symbol)


def test_all_quoted_is_exact(client, monkeypatch):
    asyncio.run(_open_spread())
    _quotes(monkeypatch, {SHORT: 1.00, LONG: 0.70})
    snap = _qqq(client)
    # short: (1.30 - 1.00) * 2 * 100 = 60; long: (0.70 - 0.90) * 2 * 100 = -40
    assert snap["unrealized_pnl"] == 20.0
    assert snap["approximate"] is False
    assert "approximate_reason" not in snap
    assert "inconsistent" not in snap


def test_unquoted_long_wing_is_approximate_at_zero(client, monkeypatch):
    asyncio.run(_open_spread())
    _quotes(monkeypatch, {SHORT: 1.00})
    snap = _qqq(client)
    # long valued at $0: (0 - 0.90) * 2 * 100 = -180; short +60
    assert snap["unrealized_pnl"] == -120.0
    assert snap["approximate"] is True
    assert LONG in snap["approximate_reason"] and "$0" in snap["approximate_reason"]
    long = _leg(snap, LONG)
    assert long["mark"] is None                     # the UI still sees it unquoted
    assert long["approximate"] is True and long["unrealized_pnl"] == -180.0
    assert _leg(snap, SHORT)["mark"] == 1.00


def test_unquoted_long_uses_its_last_mark_this_session(client, monkeypatch):
    asyncio.run(_open_spread())
    _quotes(monkeypatch, {SHORT: 1.00, LONG: 0.60})
    assert _qqq(client)["approximate"] is False
    _quotes(monkeypatch, {SHORT: 1.00})
    snap = _qqq(client)
    # long at its last mark 0.60: (0.60 - 0.90) * 200 = -60; short +60
    assert snap["unrealized_pnl"] == 0.0
    assert snap["approximate"] is True
    assert "0.60" in snap["approximate_reason"]
    assert _leg(snap, LONG)["mark"] is None


def test_last_mark_from_an_earlier_session_is_not_used(client, monkeypatch):
    asyncio.run(_open_spread())
    strategy_positions._last_marks[LONG] = (date(2026, 11, 27), 0.60)
    _quotes(monkeypatch, {SHORT: 1.00})
    assert _qqq(client)["unrealized_pnl"] == -120.0     # long at $0, not 0.60


def test_unquoted_short_leaves_open_pnl_unknown(client, monkeypatch):
    asyncio.run(_open_spread())
    _quotes(monkeypatch, {LONG: 0.70})
    snap = _qqq(client)
    assert snap["unrealized_pnl"] is None
    assert snap["approximate"] is False
    assert _leg(snap, SHORT)["mark"] is None and _leg(snap, SHORT)["unrealized_pnl"] is None


def test_unquoted_long_stock_without_a_last_mark_stays_unknown(client, monkeypatch):
    async def stock():
        async with base.session_scope() as db:
            db.add(TradeRecord(strategy_key="spy_iron_fly", symbol="SPY", side="buy",
                               quantity=100, status="open", entry_price=600.0))
    asyncio.run(stock())
    _quotes(monkeypatch, {})
    snap = client.get(URL).json()["strategies"]["spy_iron_fly"]
    assert snap["unrealized_pnl"] is None and snap["approximate"] is False


def test_duplicate_open_records_are_flagged_without_changing_numbers(client, monkeypatch):
    """Records outside today's session (e.g. written by a second backend) make the local
    open quantity exceed the session's: flag it, change nothing."""
    asyncio.run(_open_spread(qty=51, short_px=2.14, long_px=1.75))

    async def stray():
        async with base.session_scope() as db:
            for sym, side, px in ((SHORT, "sell", 2.19), (LONG, "buy", 1.79)):
                db.add(TradeRecord(strategy_key=QQQ, symbol=sym, side=side, quantity=50,
                                   status="open", entry_price=px, transmitted=True))
    asyncio.run(stray())
    _quotes(monkeypatch, {SHORT: 0.395, LONG: 0.295})
    snap = _qqq(client)
    assert snap["inconsistent"] is True
    assert "101" in snap["inconsistent_reason"] and "51" in snap["inconsistent_reason"]
    assert sorted(p["quantity"] for p in snap["positions"]) == [50, 50, 51, 51]
    expected = round((2.14 - .395) * 5100 + (.295 - 1.75) * 5100
                     + (2.19 - .395) * 5000 + (.295 - 1.79) * 5000, 2)
    assert snap["unrealized_pnl"] == expected


async def _open_fly(key="spy_iron_fly", root="SPY"):
    from app.strategies.iron_fly import store as fly_store
    opened = datetime.combine(TODAY, time(15), timezone.utc)
    legs = []
    for role, right, strike, entry in [("short_call", "C", 660, 2.00), ("short_put", "P", 660, 2.20),
                                       ("long_call", "C", 670, .35), ("long_put", "P", 650, .25)]:
        legs.append({"role": role, "action": "SELL" if role.startswith("short") else "BUY",
                     "symbol": f".{root}{TODAY:%y%m%d}{right}{strike}",
                     "occ": f"{root}{TODAY:%y%m%d}{right}{strike * 1000:08d}",
                     "right": right, "strike": strike, "qty": 2, "entry_price": entry,
                     "status": "open", "exit_qty": 0})
    fly = await fly_store.create_session(key, TODAY, status="open", ticker=root,
                                         mode="alpaca_paper", contracts=2, expiry=TODAY, legs=legs)
    await fly_store.finalize_entry(fly, key, opened)
    return {leg["role"]: leg["occ"] for leg in legs}


@pytest.mark.parametrize("unquoted, approximate", [("long_put", True), ("short_put", False)])
def test_iron_fly_unquoted_wing_vs_unquoted_short(client, monkeypatch, unquoted, approximate):
    occ = asyncio.run(_open_fly())
    marks = {"short_call": 1.50, "short_put": 2.00, "long_call": .20, "long_put": .10}
    _quotes(monkeypatch, {occ[r]: m for r, m in marks.items() if r != unquoted})
    snap = client.get(URL).json()["strategies"]["spy_iron_fly"]
    assert _leg(snap, occ[unquoted])["mark"] is None
    assert _leg(snap, occ["short_call"])["unrealized_pnl"] == 100.0   # (2.00 - 1.50) * 200
    if approximate:
        # shorts +100 +40, long call -30, long put at $0: -50
        assert snap["unrealized_pnl"] == 60.0 and snap["approximate"] is True
        assert occ["long_put"] in snap["approximate_reason"]
    else:
        assert snap["unrealized_pnl"] is None and snap["approximate"] is False


def test_uneven_partial_close_is_not_flagged(client, monkeypatch):
    """One record per leg at different quantities (the runner then sets open_qty to the
    smaller leg) is a clean ledger, not a duplicate."""
    async def setup():
        ids = await _open_spread(qty=51)
        async with base.session_scope() as db:
            (await db.get(TradeRecord, ids["buy"])).quantity = 50
        sess = await spread_store.get_session(QQQ, TODAY)
        sess["data"]["open_qty"] = 50
        await spread_store.save(sess)
    asyncio.run(setup())
    _quotes(monkeypatch, {SHORT: 1.00, LONG: 0.70})
    assert "inconsistent" not in _qqq(client)
