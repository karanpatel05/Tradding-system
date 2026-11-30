"""Physical SPY expiration and delivery in the shared account, including operator kills."""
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
from app.engine.worker import close_open_trades
from app.strategies.xsp_iron_fly import store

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
    lot_id = None
    if shares:
        async with base.session_scope() as db:
            lot = TradeRecord(strategy_key=KEY, symbol="SPY", side="buy" if shares > 0 else "sell",
                              quantity=abs(shares),
                              transmitted=True, status="open", entry_price=742, entry_time=CLOSE)
            db.add(lot)
            await db.flush()
            lot_id = lot.id
    evidence = {"status": proof, "shares": shares, "legs": {"wing": {"quantity": 1}}}
    if lot_id is not None:
        evidence["stock_trade_id"] = lot_id
    await store.create_session(KEY, DAY, status=status, ticker="SPY", mode="alpaca_paper",
                               close_time=CLOSE, legs=[{"symbol": symbol, "role": "wing",
                                                       "occ": symbol, "action": "BUY"}],
                               fills=[{"symbol": symbol, "kind": "entry", "side": "BUY", "qty": 1}],
                               reconciliation={"exit_policy": "broker_expiry", "expiry": evidence})
    return lot_id


@pytest.mark.asyncio
async def test_confirmed_expiration_retires_tagged_contract_in_normal_ledger(broker):
    await session("settled", "confirmed")
    assert await ledger.app_net_positions() == {}
    assert await ledger.app_net_positions(include_expired=True) == {CALL: 1}
    assert (await fetch_snapshot())["issues"] == []
    assert await recovery.local_open_positions() == {}
    assert broker["writes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected_issue", [("pending", False), ("ambiguous", True)])
async def test_awaiting_posting_keeps_option_and_only_defers_expected_gap(broker, status, expected_issue):
    await session("expiry_pending", status)
    assert await recovery.local_open_positions() == {CALL: 1}
    assert await ledger.app_net_positions() == {CALL: 1}
    assert bool((await fetch_snapshot())["issues"]) == expected_issue
    # An extra app-owned contract is unrelated to the pending option quantity.
    broker["orders"][0]["filled_qty"] = "2"
    assert (await fetch_snapshot())["issues"]


@pytest.mark.asyncio
async def test_explicit_kill_closes_only_proved_shares_at_actual_fill(broker):
    lot_id = await session("shares_open", "confirmed", shares=100)
    broker["shares"] = 100
    assert await ledger.app_net_positions() == {"SPY": 100}
    assert await recovery.local_open_positions() == {"SPY": 100}
    assert (await fetch_snapshot())["issues"] == []
    assert broker["writes"] == []
    await orders.flatten_all()
    assert len(broker["writes"]) == 1
    sale = broker["writes"][0]
    assert (sale["symbol"], sale["side"], sale["qty"]) == ("SPY", "sell", "100")
    assert sale["client_order_id"].startswith("tsys-spy_iron_fly-SPY-")
    async with base.session_scope() as db:
        lot = await db.get(TradeRecord, lot_id)
        assert (lot.status, lot.broker_order_id, lot.exit_price, lot.pnl) == (
            "closed", "kill-exit", 751.25, 925)
    assert await ledger.app_net_positions() == {}
    assert await recovery.local_open_positions() == {}
    assert (await fetch_snapshot())["issues"] == []
    assert "No open positions" in await orders.flatten_all()
    assert len(broker["writes"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("qty,manual", [(100.25, False), (100, True)])
async def test_ambiguous_shared_stock_is_preserved_on_kill(broker, qty, manual):
    lot_id = await session("shares_open", "confirmed", shares=100)
    broker["shares"] = qty
    if manual:  # equal aggregate balances still do not show who owns today's remaining lot
        broker["orders"].append({"id": "other", "client_order_id": "manual", "symbol": "SPY",
                                 "status": "filled", "filled_qty": "1", "filled_at": FILL.isoformat()})
    with pytest.raises(RuntimeError, match="reconciliation"):
        await orders.flatten_all()
    assert broker["writes"] == []
    assert await close_open_trades() == 0
    async with base.session_scope() as db:
        assert (await db.get(TradeRecord, lot_id)).status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("order_status", ["canceled", "partially_filled"])
async def test_verified_partial_stock_close_survives_restart_and_final_kill(broker, order_status):
    from app.engine import order_store

    lot_id = await session("shares_open", "confirmed", shares=100)
    ref = await order_store.record_intent(KEY, "SPY", "exit_long", 100)
    await order_store.mark_perm_id(ref, "partial")
    order = {"id": "partial", "client_order_id": ac.tag(ref), "status": order_status,
             "symbol": "SPY", "side": "sell", "filled_qty": "40", "filled_avg_price": "750",
             "updated_at": FILL.isoformat()}
    broker["orders"].append(order)
    broker["shares"] = 60
    for _ in range(2):
        assert (await fetch_snapshot())["issues"] == []
        assert await recovery.local_open_positions() == {"SPY": 60}
        row = await store.get_session(KEY, DAY)
        fills = row["reconciliation"]["expiry"]["stock_fills"]
        assert [(f["order_id"], f["quantity"]) for f in fills] == [("partial", 40)]
    assert broker["writes"] == []
    order["status"] = "canceled"
    await orders.flatten_all()
    assert [sale["qty"] for sale in broker["writes"]] == ["60"]
    assert await ledger.app_net_positions() == {}
    async with base.session_scope() as db:
        lot = await db.get(TradeRecord, lot_id)
        assert (lot.status, lot.quantity, lot.exit_price, lot.pnl) == ("closed", 100, 750.75, 875)
    fills = (await store.get_session(KEY, DAY))["reconciliation"]["expiry"]["stock_fills"]
    assert {f["order_id"]: f["quantity"] for f in fills} == {"partial": 40, "kill-exit": 60}


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
async def test_recovery_rechecks_both_sides_after_a_simultaneous_expiry_or_stock_fill(
        broker, monkeypatch, delivered):
    from app.engine import order_store
    from app.strategies.xsp_iron_fly import spy_settlement

    async def no_op():
        pass
    monkeypatch.setattr(spy_settlement, "reconcile_pending_spy_expiries", no_op)
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    if delivered:
        await session("shares_open", "confirmed", shares=100)
        broker["shares"] = 100
    else:
        await session("expiry_pending", "pending")
    comparisons = []

    async def race():
        snapshot = await fetch_snapshot()
        comparisons.append({p.symbol: p.qty for p in snapshot["positions"]})
        if len(comparisons) == 1:
            if delivered:
                ref = await order_store.record_intent(KEY, "SPY", "exit_long", 100)
                broker["orders"].append({"id": "partial", "client_order_id": ac.tag(ref), "symbol": "SPY",
                                         "status": "canceled", "side": "sell", "filled_qty": "40",
                                         "filled_avg_price": "750", "updated_at": FILL.isoformat()})
                broker["shares"] = 60
                assert (await ledger.reconcile_spy_share_close()).issue is None
            else:
                saved = await store.get_session(KEY, DAY)
                saved["status"] = "settled"
                saved["reconciliation"]["expiry"]["status"] = "confirmed"
                await store.save(saved)
        return snapshot

    monkeypatch.setattr(recovery, "fetch_snapshot", race)
    assert await recovery.run_recovery()
    expected = [{"SPY": 100}, {"SPY": 60}] if delivered else [{CALL: 1}, {}]
    assert comparisons == expected
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_long_put_delivery_remains_short_stock_until_operator_covers(broker):
    put = CALL.replace("C00742", "P00742")
    broker["orders"][0]["symbol"] = put
    lot_id = await session("shares_open", "confirmed", shares=-100, symbol=put)
    broker["shares"] = -100
    assert await ledger.app_net_positions() == {"SPY": -100}
    assert await recovery.local_open_positions() == {"SPY": -100}
    assert (await fetch_snapshot())["issues"] == []
    assert broker["writes"] == []
    await orders.flatten_all()
    assert [(o["side"], o["qty"]) for o in broker["writes"]] == [("buy", "100")]
    async with base.session_scope() as db:
        lot = await db.get(TradeRecord, lot_id)
        assert (lot.status, lot.exit_price, lot.pnl) == ("closed", 751.25, -925)
    assert await ledger.app_net_positions() == {}
