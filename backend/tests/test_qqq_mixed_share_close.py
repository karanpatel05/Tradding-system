"""The user's 12-19 decision: a pin day's lot closed partly by Alpaca's marked liquidation
and partly by the app's tagged kill share order, summing EXACTLY to the lot (right side,
the account flat for it), is booked and settles the day - each part at its own price,
Alpaca's with source alpaca_liquidation, the kill's with source kill_switch, never counted
twice. Anything that doesn't add up exactly stays alert-only (booked by hand)."""
from datetime import timedelta

import pytest

from app.broker import ledger
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_kill_hold_to_expiry import KILL_AT, kill_order, pin_day
from tests.test_qqq_expiry import DEC2, KEY, _trades
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_share_liquidation import (alerts, assert_unbooked, flat, liq,  # noqa: F401
                                              untagged)


async def a_pass(at=KILL_AT):
    await expiry.reconcile_pending_qqq_expiries(now=at)


@pytest.mark.asyncio
async def test_exact_60_plus_40_is_booked_and_settled(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, 665.0, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    await a_pass()
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled"
    assert sorted((f["order_id"], f["quantity"], f["price"], f["source"])
                  for f in row["data"]["expiry"]["stock_fills"]) == [
        ("a1", 60, 665.0, "alpaca_liquidation"), ("k1", 40, 666.0, "kill_switch")]
    close = row["data"]["expiry"]["share_close"]
    assert (close["source"], close["quantity"], close["price"], close["pnl"]) == (
        "mixed", 100, 665.4, -240.0)
    assert row["realized_pnl"] == -200.0                       # legs +80 - 40, shares -240
    lot = [t for t in await _trades() if t.symbol == "QQQ"][0]
    assert (lot.status, lot.exit_price, lot.pnl) == ("closed", 665.4, -240.0)
    # Never counted twice: the kill's 40 net through its tagged order, Alpaca's 60 through
    # the booked stock_fills; the app holds nothing.
    assert await ledger.app_net_positions() == {}
    assert not alerts(broker, "book it by hand") and not alerts(broker, "still open")


@pytest.mark.asyncio
async def test_60_plus_30_is_alert_only(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 30, 666.0, qty=30)
    broker["positions"] = [{"symbol": "QQQ", "qty": "10", "side": "short", "asset_class": "us_equity"}]
    for _ in range(2):
        await a_pass()
    await assert_unbooked()
    assert len(alerts(broker, "partly by the kill switch (30) and partly by Alpaca (60)")) == 1


@pytest.mark.asyncio
async def test_a_hand_sale_and_alpaca_is_alert_only(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 60, qty=60),
                 liq("h1", "buy", 40, qty=40, origin="client", submitted="2026-12-03T15:40:00Z")]
    flat(broker)
    for _ in range(2):
        await a_pass()
    await assert_unbooked()
    assert len(alerts(broker, "40 QQQ shares were sold outside the app")) == 1


@pytest.mark.asyncio
async def test_a_hand_sale_beside_the_kill_and_alpaca_is_alert_only(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 50, qty=50),
                 liq("h1", "buy", 10, qty=10, origin="client", submitted="2026-12-03T15:40:00Z")]
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    await a_pass()
    await assert_unbooked()


@pytest.mark.asyncio
async def test_a_restart_midway_books_once(broker, monkeypatch, untagged):  # noqa: F811
    """Alpaca's 60 first (a partial: alerted, not booked); the service restarts; the kill's 40
    then fill: the next passes book the lot exactly once."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["positions"] = [{"symbol": "QQQ", "qty": "40", "side": "short", "asset_class": "us_equity"}]
    await a_pass()
    await assert_unbooked()
    assert len(alerts(broker, "60 of the 100 delivered QQQ shares so far")) == 1
    expiry._alerted.clear()                                    # a restart forgets the memory
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    for minutes in (5, 10, 15):
        await a_pass(KILL_AT + timedelta(minutes=minutes))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled"
    assert len(alerts(broker, "closed partly by the kill switch and partly by Alpaca")) == 1
    assert len(row["data"]["expiry"]["stock_fills"]) == 2
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_a_kill_order_still_working_waits(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40, status="partially_filled")
    flat(broker)
    await a_pass()
    await assert_unbooked()


@pytest.mark.asyncio
async def test_book_share_close_refuses_an_unknown_fill_source(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    fill = {"order_id": "x", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-03T15:30:02Z", "origin": None, "broker_reason": None,
            "source": "by_hand"}
    with pytest.raises(ValueError, match="unknown share-close source"):
        await store.book_share_close(sess["id"], [fill], "mixed", KILL_AT)
    await assert_unbooked()
