"""Live Strategies page snapshots, using real session stores and stubbed market data."""
import asyncio
from datetime import datetime, time, timezone
from time import time as unix_time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.services.strategy_summary import today_et
from app.strategies.qqq_credit_spread import store as spread_store
from app.strategies.xsp_iron_fly import store as fly_store


QQQ = "qqq_credit_spread"
SPY = "spy_iron_fly"
URL = "/api/strategies/live-positions"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.main import app

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/positions.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    client = TestClient(app)  # No lifespan: engine workers stay stopped.
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


async def open_strategies(today):
    opened = datetime.combine(today, time(15), timezone.utc)
    expiry = today.strftime("%y%m%d")
    short = f"QQQ{expiry}P00640000"
    long = f"QQQ{expiry}P00639000"
    ids = await spread_store.open_leg_trades(QQQ, short, long, 3, 1.30, .90, opened)
    spread = await spread_store.create_session(QQQ, today, status="open", data={
        "trade_ids": ids, "quantity": 3, "open_qty": 2, "filled_credit": .40,
        "signal": {"right": "P", "short_symbol": short, "long_symbol": long,
                   "short_strike": 640, "long_strike": 639},
    })
    spread["realized_pnl"] = await spread_store.close_leg_trades(
        ids, {"sell": 1, "buy": .80}, opened, remaining={"sell": 2, "buy": 2})
    await spread_store.save(spread)

    legs = []
    marks = {f".QQQ{expiry}P640": .90, f".QQQ{expiry}P639": .40}
    for role, right, strike, entry, mark in [
        ("short_call", "C", 660, 2.00, 2.80),
        ("short_put", "P", 660, 2.20, 1.80),
        ("long_call", "C", 670, .35, .55),
        ("long_put", "P", 650, .25, .20),
    ]:
        occ = f"SPY{expiry}{right}{strike * 1000:08d}"
        legs.append({"role": role, "action": "SELL" if role.startswith("short") else "BUY",
                     "symbol": f".SPY{expiry}{right}{strike}", "occ": occ,
                     "right": right, "strike": strike, "qty": 2, "entry_price": entry,
                     "status": "open", "exit_qty": 0})
        marks[legs[-1]["symbol"]] = mark
    fly = await fly_store.create_session(SPY, today, status="open", ticker="SPY",
                                         mode="alpaca_paper", contracts=2, expiry=today, legs=legs)
    await fly_store.finalize_entry(fly, SPY, opened)
    # The ledger still has both short calls while the runner works the second stop.
    fly["legs"][0].update(status="stopping", exit_qty=1, exit_price=2.50)
    fly.update(fees=2.50, extra_pnl=-1.0)
    await fly_store.save(fly)
    return marks


def test_live_legs_and_pnl_follow_partial_fills_and_new_quotes(client, monkeypatch):
    from app.marketdata import facade

    today = today_et()
    marks = asyncio.run(open_strategies(today))
    received = {symbol: unix_time() for symbol in marks}

    class Streamer:
        async def quote(self, symbol, timeout):
            return self.cached_quote(symbol)[0]

        def cached_quote(self, symbol):
            mark = marks[symbol]
            return {"bid": mark - .01, "ask": mark + .01}, received[symbol]

    monkeypatch.setattr(facade, "_get_streamer", Streamer)
    response = client.get(URL)
    assert response.status_code == 200
    body = response.json()
    assert body["session_date"] == today.isoformat()
    assert set(body["strategies"]) == {QQQ, SPY}
    spread, fly = body["strategies"][QQQ], body["strategies"][SPY]
    assert spread["realized_pnl"] == 20
    assert spread["unrealized_pnl"] == -20
    assert {(p["side"], p["quantity"], p["entry_price"], p["mark"], p["unrealized_pnl"])
            for p in spread["positions"]} == {
                ("short", 2, 1.30, .90, 80), ("long", 2, .90, .40, -100)}
    assert fly["realized_pnl"] == -53.50
    assert fly["unrealized_pnl"] == 30
    by_symbol = {p["symbol"]: p for p in fly["positions"]}
    assert len(by_symbol) == 4
    call = f"SPY{today:%y%m%d}C00660000"
    assert (by_symbol[call]["quantity"], by_symbol[call]["unrealized_pnl"]) == (1, -80)

    # A cached quote can still have a bid and ask after the stream has gone stale.
    received[f".SPY{today:%y%m%d}C660"] -= 3600
    updated = client.get(URL).json()["strategies"]
    assert updated[QQQ] == spread
    assert updated[SPY]["unrealized_pnl"] is None
    assert updated[SPY]["realized_pnl"] == -53.50
    missing = next(p for p in updated[SPY]["positions"] if p["symbol"] == call)
    assert missing["mark"] is None and missing["unrealized_pnl"] is None
    assert len(updated[SPY]["positions"]) == 4


def test_flat_strategies_show_zero_open_pnl(client):
    response = client.get(URL)
    assert response.status_code == 200
    by_key = response.json()["strategies"]
    assert set(by_key) == {QQQ, SPY}
    for snapshot in by_key.values():
        assert snapshot["positions"] == []
        assert snapshot["unrealized_pnl"] == 0
        assert snapshot["realized_pnl"] == 0


def test_working_entry_and_skipped_session(client):
    today = today_et()
    asyncio.run(spread_store.create_session(QQQ, today, status="entering"))
    asyncio.run(fly_store.create_session(SPY, today, status="skipped"))
    snapshots = client.get(URL).json()["strategies"]
    assert snapshots[QQQ] == {"positions": None, "unrealized_pnl": None, "realized_pnl": 0}
    assert snapshots[SPY] == {"positions": [], "unrealized_pnl": 0, "realized_pnl": 0}


def test_position_source_failure_keeps_the_other_strategy_visible(client, monkeypatch):
    from app.services import strategy_positions

    read_positions = strategy_positions.live_positions

    async def fail_one_strategy(strat, today):
        if strat.key == SPY:
            raise RuntimeError("Fly position store unavailable")
        return await read_positions(strat, today)

    monkeypatch.setattr(strategy_positions, "live_positions", fail_one_strategy)
    response = client.get(URL)
    assert response.status_code == 200
    by_key = response.json()["strategies"]
    assert by_key[SPY] is None
    assert by_key[QQQ]["positions"] == [] and by_key[QQQ]["unrealized_pnl"] == 0
