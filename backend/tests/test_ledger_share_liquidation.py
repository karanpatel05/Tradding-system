"""The ledger side of ADR-0022 section 8 (PR C, BACKEND): once a pin day's delivered QQQ
shares are booked as liquidated by Alpaca (``data.expiry.stock_fills`` with source
"alpaca_liquidation", settled), the app ledger nets them out; kill-switch sales are tagged
app orders it already nets, so they are never subtracted; anything inconsistent fails
closed; and ``ledger.broker_share_orders`` returns only Alpaca's untagged QQQ stock orders."""
from datetime import datetime, timezone

import pytest

from app.broker import ledger, orders
from app.db import base
from app.db.models import QqqSpreadSession
from app.strategies.qqq_credit_spread import store
from tests.test_kill_hold_to_expiry import KILL_AT, kill_order, pin_day
from tests.test_qqq_expiry import C663, C664, DEC2, KEY, _mleg
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")


def liq_fill(oid="liq-1", qty=100, price=665.0):
    return {"order_id": oid, "activity_id": None, "quantity": qty, "price": price,
            "time": "2026-12-03T15:30:02Z", "origin": "broker", "broker_reason": "liquidation"}


def liq_order(oid="liq-1", side="buy", qty=100):
    """Alpaca's own (untagged) liquidation of the short lot."""
    return {"id": oid, "client_order_id": f"{oid}-uuid", "symbol": "QQQ", "side": side,
            "order_class": "simple", "asset_class": "us_equity", "qty": str(qty),
            "filled_qty": str(qty), "filled_avg_price": "665", "status": "filled",
            "submitted_at": "2026-12-03T15:30:00Z", "filled_at": "2026-12-03T15:30:02Z",
            "origin": "broker", "broker_reason": "liquidation"}


@pytest.mark.asyncio
async def test_a_booked_alpaca_liquidation_nets_the_lot_out(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    broker["orders"]["liq-1"] = liq_order()          # untagged: the app's fills never see it
    assert await ledger.app_net_positions() == {"QQQ": -100}
    row, booked = await store.book_share_close(sess["id"], [liq_fill()], "alpaca_liquidation",
                                               KILL_AT)
    assert booked and row["status"] == "settled"
    assert await ledger.app_net_positions() == {}
    broker["positions"] = []                         # Alpaca flat too: the kill has nothing
    assert (await orders.flatten_all()).endswith("No open positions.")
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_an_unbooked_or_hand_sale_still_shows_the_shares(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    hand = liq_order("hand") | {"origin": "client"}
    broker["orders"]["hand"] = hand                   # sold by hand in the Alpaca UI
    assert await ledger.app_net_positions() == {"QQQ": -100}


@pytest.mark.asyncio
async def test_stock_fills_on_a_row_not_settled_move_nothing(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    async with base.session_scope() as db:
        row = await db.get(QqqSpreadSession, sess["id"])
        data = dict(row.data)
        data["expiry"] = {**data["expiry"],
                          "stock_fills": [liq_fill() | {"source": "alpaca_liquidation"}]}
        row.data = data                               # still shares_open
    assert await ledger.app_net_positions() == {"QQQ": -100}


@pytest.mark.asyncio
async def test_kill_switch_fills_are_never_subtracted(broker, monkeypatch):  # noqa: F811
    from app.strategies.qqq_credit_spread import expiry
    await pin_day(broker, monkeypatch)
    broker["orders"]["k"] = kill_order("k", "buy", 100)      # tagged: _accumulate nets it
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    assert await ledger.app_net_positions() == {}            # not +100 (double count)


async def _settle_with(sess, fills):
    async with base.session_scope() as db:
        row = await db.get(QqqSpreadSession, sess["id"])
        data = dict(row.data)
        data["expiry"] = {**data["expiry"], "stock_fills": fills}
        row.data, row.status = data, "settled"


@pytest.mark.asyncio
async def test_a_recorded_sale_beyond_the_lot_fails_closed(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    await _settle_with(sess, [liq_fill(qty=150) | {"source": "alpaca_liquidation"}])
    with pytest.raises(store.ShareLiquidationLedgerError, match="exceeds the delivered lot"):
        await ledger.app_net_positions()


@pytest.mark.asyncio
async def test_a_liquidation_order_that_is_also_an_app_order_fails_closed(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    broker["orders"]["k"] = kill_order("k", "buy", 100)
    await _settle_with(sess, [liq_fill("k") | {"source": "alpaca_liquidation"}])
    with pytest.raises(store.ShareLiquidationLedgerError, match="also an app order"):
        await ledger.app_net_positions()


@pytest.mark.asyncio
async def test_a_sale_split_in_two_orders_nets_once(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    for oid, q in (("liq-1", 60), ("liq-2", 40)):
        broker["orders"][oid] = liq_order(oid, qty=q)
    await store.book_share_close(sess["id"], [liq_fill("liq-1", 60), liq_fill("liq-2", 40)],
                                 "alpaca_liquidation", KILL_AT)
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_a_long_lot_liquidation_nets_out_too(broker, monkeypatch):  # noqa: F811
    from tests.test_kill_hold_to_expiry import second_pin_day
    monkeypatch.setattr(ledger, "_now", lambda: KILL_AT.astimezone(ledger._ET))
    day3 = await second_pin_day(broker, monkeypatch, long_lot=True)
    sess = await store.get_session(KEY, day3)
    shares = await store.expiry_adjustments(KEY, {day3})
    assert shares == ({}, 100)
    await store.book_share_close(sess["id"], [liq_fill(qty=100)], "alpaca_liquidation", KILL_AT)
    assert await store.expiry_adjustments(KEY, {day3}) == ({}, 0)


@pytest.mark.asyncio
async def test_broker_share_orders_returns_only_alpacas_untagged_qqq_stock_orders(
        broker, monkeypatch):  # noqa: F811
    from app.broker import alpaca_client as ac
    broker["orders"] = {
        "liq": liq_order("liq"),
        "kill": kill_order("kill", "buy", 100),                     # tagged: left out
        "opt": _mleg("opt", C663, C664, 0.8, 0.4) | {"client_order_id": "x-uuid"},
        "other": liq_order("other") | {"symbol": "SPY"},
    }
    assert not ac.is_app_owned("liq-uuid")
    got = await ledger.broker_share_orders(datetime(2026, 12, 3, tzinfo=timezone.utc))
    assert [o["id"] for o in got] == ["liq"]
    assert got[0]["origin"] == "broker" and got[0]["filled_avg_price"] == "665"
