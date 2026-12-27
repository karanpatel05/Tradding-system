"""The removed SPY iron fly's frozen expiry history in the app ledger (ADR-0013).

Alpaca's order history keeps the fly's tagged fills forever. Its expired legs and the
shares delivered at expiry leave the ledger only through the confirmed proofs in the kept
SPY session rows, read by ``app.broker.legacy_spy``. Without the delivered shares, the
tagged sale of a delivered lot would show as a phantom short SPY stock position that
recovery would flag and the kill switch would try to buy back."""
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.broker import alpaca_client as ac, ledger, orders
from app.config import get_settings
from app.db import base
from app.db.models import TradeRecord
from app.engine import recovery
from app.engine.reconciliation import fetch_snapshot
from app.strategies.iron_fly import store

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

KEY = "spy_iron_fly"
DAY = date(2020, 11, 30)
CLOSE = datetime(2020, 11, 30, 21, tzinfo=timezone.utc)
FILL = datetime(2020, 12, 1, 15, tzinfo=timezone.utc)
CALL = "SPY201130C00742000"


@pytest_asyncio.fixture
async def broker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/spy.db")
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    await base.init_db()
    settings = get_settings()
    monkeypatch.setattr(settings, "enable_live_orders", True)
    monkeypatch.setattr(ac, "configured", lambda: True)
    monkeypatch.setattr(ac, "base_url", lambda: "https://paper-api.alpaca.markets")
    state = {"orders": [{"id": "entry", "client_order_id": "tsys-entry", "symbol": CALL,
                         "side": "buy", "filled_qty": "1", "status": "filled"}],
             "shares": 0, "writes": []}

    async def request(method, path, *, json=None, params=None, **kwargs):
        if method == "GET" and path == "/v2/orders":
            return list(state["orders"])
        if method == "GET" and path == "/v2/positions":
            return ([{"symbol": "SPY", "side": "short" if state["shares"] < 0 else "long",
                      "qty": str(abs(state["shares"]))}]
                    if state["shares"] else [])
        if method == "POST" and path == "/v2/orders":
            state["writes"].append(json)
            state["shares"] += int(json["qty"]) * (1 if json["side"] == "buy" else -1)
            row = {**json, "id": "kill-exit", "status": "filled",
                   "filled_qty": json["qty"], "filled_avg_price": "751.25",
                   "filled_at": FILL.isoformat()}
            state["orders"].append(row)
            return row
        raise AssertionError((method, path))

    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(ledger, "request", request)
    monkeypatch.setattr(orders, "_FLATTEN_WAIT", 0)
    yield state
    await engine.dispose()


async def session(status, proof, *, shares=0, symbol=CALL):
    evidence = {"status": proof, "shares": shares, "legs": {"wing": {"quantity": 1}}}
    await store.create_session(KEY, DAY, status=status, ticker="SPY", mode="alpaca_paper",
                               close_time=CLOSE, legs=[{"symbol": symbol, "role": "wing",
                                                       "occ": symbol, "action": "BUY"}],
                               fills=[{"symbol": symbol, "kind": "entry", "side": "BUY", "qty": 1}],
                               reconciliation={"exit_policy": "broker_expiry", "expiry": evidence})


def _stock_exit(side, qty=100):
    """The tagged market order that closed a delivered lot, long ago."""
    return {"id": f"exit-{side}", "client_order_id": f"tsys-spy_iron_fly-SPY-{side}",
            "symbol": "SPY", "side": side, "filled_qty": str(qty), "status": "filled",
            "filled_avg_price": "751.25", "filled_at": FILL.isoformat()}


@pytest.mark.asyncio
async def test_confirmed_expiration_retires_tagged_contract_in_normal_ledger(broker):
    await session("settled", "confirmed")
    assert await ledger.app_net_positions() == {}
    assert await ledger.app_net_positions(include_expired=True) == {CALL: 1}
    assert (await fetch_snapshot())["issues"] == []
    assert await recovery.local_open_positions() == {}
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_legacy_reader_returns_retired_legs_and_delivered_shares(broker):
    from app.broker import legacy_spy
    await session("settled", "confirmed", shares=100)
    assert await legacy_spy.spy_expiry_adjustments({DAY}) == ({CALL: 1}, 100)
    assert await legacy_spy.spy_expiry_adjustments({date(2020, 12, 1)}) == ({}, 0)


@pytest.mark.asyncio
async def test_sold_delivered_shares_leave_no_phantom_short(broker):
    """Long call exercised: +100 SPY delivered, later sold by a tagged order."""
    await session("settled", "confirmed", shares=100)
    broker["orders"].append(_stock_exit("sell"))
    assert await ledger.app_net_positions() == {}
    assert (await fetch_snapshot())["issues"] == []
    assert await recovery.local_open_positions() == {}
    assert await orders.flatten_all() == "No open positions."
    assert broker["writes"] == []                       # the kill switch buys nothing back


@pytest.mark.asyncio
async def test_covered_short_delivery_leaves_no_phantom_long(broker):
    """Long put exercised: -100 SPY delivered, later bought back by a tagged order."""
    put = CALL.replace("C00742", "P00742")
    broker["orders"][0]["symbol"] = put
    await session("settled", "confirmed", shares=-100, symbol=put)
    broker["orders"].append(_stock_exit("buy"))
    assert await ledger.app_net_positions() == {}
    assert await orders.flatten_all() == "No open positions."
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_without_the_delivered_shares_the_sale_would_be_a_phantom_short(broker, monkeypatch):
    """Why the reader must return the shares, not only the retired legs."""
    from app.broker import legacy_spy
    await session("settled", "confirmed", shares=100)
    broker["orders"].append(_stock_exit("sell"))
    real = legacy_spy.spy_expiry_adjustments

    async def legs_only(days):
        retired, _ = await real(days)
        return retired, 0
    monkeypatch.setattr(legacy_spy, "spy_expiry_adjustments", legs_only)
    assert await ledger.app_net_positions() == {"SPY": -100}
