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

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")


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
    assert not alerts(broker, "book it by hand")              # waits; no premature alert
    assert not alerts(broker, "partly by the kill switch")
    broker["orders"]["k1"]["status"] = "filled"               # then it books
    await a_pass(KILL_AT + timedelta(minutes=5))
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"


@pytest.mark.asyncio
async def test_book_share_close_refuses_an_unknown_fill_source(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    fill = {"order_id": "x", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-03T15:30:02Z", "origin": None, "broker_reason": None,
            "source": "by_hand"}
    with pytest.raises(ValueError, match="unknown share-close source"):
        await store.book_share_close(sess["id"], [fill], "mixed", KILL_AT)
    await assert_unbooked()


@pytest.mark.asyncio
async def test_the_kill_endpoint_books_alpacas_part_first(broker, monkeypatch):  # noqa: F811
    """Alpaca sold 60 before the kill; the kill's 40 filled at once: the endpoint's booking
    settles the mixed lot with no 'still open' alert from the kill matcher first."""
    from app.routers import dashboard
    order = []

    async def alp(now=None):
        order.append("alpaca")

    async def kill(now=None):
        order.append("kill")
    monkeypatch.setattr(expiry, "book_alpaca_share_liquidations", alp)
    monkeypatch.setattr(expiry, "book_kill_share_sales", kill)

    class Report:
        fully_flat = flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {}

    async def kill_all(flatten=None):
        return Report()

    async def none(*a, **k):
        return None

    async def held(**k):
        return set()

    async def closed(**k):
        return 0
    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    await dashboard.kill_switch()
    assert order == ["alpaca", "kill"]


@pytest.mark.asyncio
async def test_two_lots_netted_kill_and_alpaca_both_book(broker, monkeypatch, untagged):  # noqa: F811
    """r01: one netted kill of 200 fills 60 then cancels; Alpaca buys 140; the account is
    flat. 12-02 = kill 60 + Alpaca 40 (mixed), 12-03 = Alpaca 100. The 12-03 lot is built
    without its option fills, so the ledger is set to what it would hold: -200 + the kill's
    60 = -140 (the single-lot test above checks S5 against the real ledger)."""
    from tests.test_kill_hold_to_expiry import second_pin_day
    from tests.test_qqq_share_liquidation import kill_at, net
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_at("k1", 60, 200, status="canceled")
    untagged.append(liq("a1", "buy", 140, qty=140, submitted="2026-12-04T14:31:00Z"))
    flat(broker)
    await net(monkeypatch, -140)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    a, b = await store.get_session(KEY, DEC2), await store.get_session(KEY, day3)
    assert (a["status"], b["status"]) == ("settled", "settled")
    assert sorted((f["order_id"], f["quantity"], f["source"])
                  for f in a["data"]["expiry"]["stock_fills"]) == [
        ("a1", 40, "alpaca_liquidation"), ("k1", 60, "kill_switch")]
    assert [(f["order_id"], f["quantity"], f["source"]) for f in b["data"]["expiry"]["stock_fills"]] == [
        ("a1", 100, "alpaca_liquidation")]
    assert not alerts(broker, "the account holds") and not alerts(broker, "book it by hand")


@pytest.mark.asyncio
async def test_a_waiting_mixed_lot_never_blocks_a_whole_one(broker, monkeypatch, untagged):  # noqa: F811
    """12-02: the kill has bought 20 of its 40 (still working) + Alpaca 80 (waits); 12-03:
    Alpaca 100 - books (S5 counts the 80 Alpaca already sold from the waiting lot).
    Account: -200 + 20 + 180 = flat; ledger: -200 + the kill's tagged 20 = -180."""
    from tests.test_kill_hold_to_expiry import second_pin_day
    from tests.test_qqq_share_liquidation import net
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 20, 666.0, qty=40, status="partially_filled")
    untagged += [liq("a1", "buy", 80, qty=80), liq("b1", "buy", 100, submitted="2026-12-04T14:31:00Z")]
    flat(broker)
    await net(monkeypatch, -180)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked(DEC2)
    assert (await store.get_session(KEY, day3))["status"] == "settled"
    assert not alerts(broker, "the account holds") and not alerts(broker, "book it by hand")


@pytest.mark.asyncio
async def test_the_open_one_shot_books_a_mixed_lot_without_a_still_open_alert(
        broker, monkeypatch, untagged):  # noqa: F811
    """kill_share_close.run_pass(book_first=True) runs Alpaca's matcher before the kill's."""
    from app.engine import kill_share_close as ksc
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    await ksc.run_pass(KILL_AT, book_first=True)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    assert not alerts(broker, "still open") and not alerts(broker, "book it by hand")


@pytest.mark.asyncio
async def test_a_working_kill_order_that_ends_short_alerts_once(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 30, 666.0, qty=40, status="partially_filled")
    broker["positions"] = [{"symbol": "QQQ", "qty": "10", "side": "short", "asset_class": "us_equity"}]
    await a_pass()
    assert not alerts(broker, "partly by the kill switch")            # waits while it works
    broker["orders"]["k1"]["status"] = "canceled"                     # ends short: 30 + 60
    for minutes in (5, 10):
        await a_pass(KILL_AT + timedelta(minutes=minutes))
    await assert_unbooked()
    assert len(alerts(broker, "partly by the kill switch (30) and partly by Alpaca (60)")) == 1


# --- CODE REVIEWER round 1 on e4f7d45 -----------------------------------------------------
@pytest.mark.asyncio
async def test_m02_no_still_open_alert_while_alpacas_order_is_working(broker, monkeypatch, untagged):  # noqa: F811
    """B canceled the kill after it bought 40; Alpaca's 60 is still partially filled: the
    Alpaca matcher waits (S8), and the kill matcher must not alert '60 still open' first."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 30, qty=60, status="partially_filled"))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=100, status="canceled")
    broker["positions"] = [{"symbol": "QQQ", "qty": "30", "side": "short", "asset_class": "us_equity"}]
    await a_pass()
    assert not alerts(broker, "still open") and not alerts(broker, "book it by hand")
    untagged[-1].update(status="filled", filled_qty="60")            # Alpaca finishes
    flat(broker)
    await a_pass(KILL_AT + timedelta(minutes=5))
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    assert not alerts(broker, "still open")


@pytest.mark.asyncio
async def test_a_kill_short_with_no_alpaca_sale_still_alerts(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=100, status="canceled")
    broker["positions"] = [{"symbol": "QQQ", "qty": "60", "side": "short", "asset_class": "us_equity"}]
    await a_pass()
    assert len(alerts(broker, "bought back 40 of 100 delivered QQQ shares; 60 still open")) == 1


@pytest.mark.asyncio
async def test_m24_a_lot_the_kill_sold_whole_is_never_booked_by_alpacas_matcher(
        broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 100, 666.0)
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()                                          # the kill matcher's job
    await expiry.book_kill_share_sales(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["data"]["expiry"]["share_close"]["source"] == "kill_switch"


@pytest.mark.asyncio
async def test_m19_a_mixed_lots_kill_fills_are_never_offered_again(broker, monkeypatch, untagged):  # noqa: F811
    """A netted kill order bought 40 and was canceled; Alpaca 60: 12-02 books mixed (k1 40).
    A later kill of 100 for 12-03 books 12-03 from k2 alone: k1's 40 are used, never reused."""
    from tests.test_kill_hold_to_expiry import second_pin_day
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=200, status="canceled")
    untagged.append(liq("a1", "buy", 60, qty=60))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    broker["orders"]["k2"] = kill_order("k2", "buy", 100, 667.0) | {
        "submitted_at": "2026-12-04T15:00:00Z", "filled_at": "2026-12-04T15:00:02Z"}
    await expiry.book_kill_share_sales(KILL_AT + timedelta(days=1))
    row = await store.get_session(KEY, day3)
    assert [(f["order_id"], f["quantity"]) for f in row["data"]["expiry"]["stock_fills"]] == [("k2", 100)]
    assert not alerts(broker, "beyond the delivered")


@pytest.mark.asyncio
async def test_m22_a_hand_sale_beside_a_working_kill_alerts_the_hand_sale(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 50, qty=50),
                 liq("h1", "buy", 10, qty=10, origin="client", submitted="2026-12-03T15:40:00Z")]
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40, status="partially_filled")
    flat(broker)
    await a_pass()
    await assert_unbooked()
    hand = alerts(broker, "10 QQQ shares were sold outside the app")
    assert len(hand) == 1 and "kill switch's 40" in hand[0]


@pytest.mark.asyncio
async def test_the_kill_endpoint_survives_alpacas_matcher_raising(broker, monkeypatch):  # noqa: F811
    from app.routers import dashboard
    ran = []

    async def boom(now=None):
        raise RuntimeError("feed down")

    async def kill(now=None):
        ran.append("kill")
    monkeypatch.setattr(expiry, "book_alpaca_share_liquidations", boom)
    monkeypatch.setattr(expiry, "book_kill_share_sales", kill)

    class Report:
        fully_flat = flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {}

    async def kill_all(flatten=None):
        return Report()

    async def none(*a, **k):
        return None

    async def held(**k):
        return set()

    async def closed(**k):
        return 0
    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    assert "trades_closed" in await dashboard.kill_switch()
    assert ran == ["kill"]


# --- CODE REVIEWER round 2 on 8e021f4 -------------------------------------------------------
@pytest.mark.asyncio
async def test_m06_an_unfilled_working_kill_holds_the_alpaca_partial_alert(broker, monkeypatch, untagged):  # noqa: F811
    """Alpaca filled 60 (final); the kill's 40 is accepted, unfilled: no 'so far, book it by
    hand' (S2) alert; once the kill fills, the lot books mixed."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, qty=60))
    broker["orders"]["k1"] = kill_order("k1", "buy", 0, 666.0, qty=40, status="accepted")
    broker["positions"] = [{"symbol": "QQQ", "qty": "40", "side": "short", "asset_class": "us_equity"}]
    await a_pass()
    await assert_unbooked()
    assert not alerts(broker, "so far") and not alerts(broker, "book it by hand")
    broker["orders"]["k1"].update(status="filled", filled_qty="40", filled_avg_price="666",
                                  filled_at="2026-12-03T15:30:02Z")
    flat(broker)
    await a_pass(KILL_AT + timedelta(minutes=5))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["source"] == "mixed"
    assert not alerts(broker, "so far")


@pytest.mark.asyncio
async def test_a_whole_alpaca_close_still_books_beside_a_working_kill(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    broker["orders"]["k1"] = kill_order("k1", "buy", 0, 666.0, qty=100, status="accepted")
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["source"] == "alpaca_liquidation"


@pytest.mark.asyncio
async def test_m21_the_opens_pending_send_places_the_kill_part(broker, monkeypatch, untagged):  # noqa: F811
    """#170: a pre-market kill left the close pending; Alpaca sold 60 before the open; at
    09:30:05 the pending close sends the remaining 40 (accepted, unfilled): no by-hand alert
    while it works; when it fills, the lot books mixed."""
    from app.engine import kill_share_close as ksc
    from tests.test_kill_shares_at_open import OPEN_05, PRE_OPEN, accept_writes, short_lot
    from tests.test_qqq_awaiting_expiry import _at
    from app.broker import orders
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, PRE_OPEN)
    broker["positions"] = short_lot()
    accept_writes(monkeypatch, broker, fill=False)
    await orders.flatten_all()
    assert (await ksc._state())["status"] == "pending"
    untagged.append(liq("a1", "buy", 60, qty=60, submitted="2026-12-04T14:30:00Z"))
    broker["positions"] = short_lot(40)
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    oid = (await ksc._state())["order_id"]
    await a_pass(OPEN_05)
    await assert_unbooked()
    assert not alerts(broker, "so far") and not alerts(broker, "partly by the kill switch (")
    broker["orders"][oid].update(status="filled", filled_qty="40", filled_avg_price="666",
                                 filled_at="2026-12-04T14:30:06Z")
    flat(broker)
    await a_pass(OPEN_05 + timedelta(minutes=5))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["source"] == "mixed"


@pytest.mark.asyncio
async def test_m21b_the_open_one_shot_books_first_without_s2_before_its_send(broker, monkeypatch, untagged):  # noqa: F811
    """The one-shot at 09:30:05 books first (run_pass(book_first=True)): Alpaca's 60 are
    final but the kill's part is still only a pending close - no S2 alert; the send then
    places 40, and once filled the lot books mixed."""
    from app.engine import kill_share_close as ksc
    from tests.test_kill_shares_at_open import OPEN_05, PRE_OPEN, accept_writes, short_lot
    from tests.test_qqq_awaiting_expiry import _at
    from app.broker import orders
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, PRE_OPEN)
    broker["positions"] = short_lot()
    accept_writes(monkeypatch, broker, fill=False)
    await orders.flatten_all()
    untagged.append(liq("a1", "buy", 60, qty=60, submitted="2026-12-04T14:30:00Z"))
    broker["positions"] = short_lot(40)
    _at(monkeypatch, OPEN_05)
    await ksc.run_pass(OPEN_05, book_first=True)                    # books first, then sends
    assert (await ksc._state())["status"] == "sent"
    assert not alerts(broker, "so far") and not alerts(broker, "partly by the kill switch (")
    oid = (await ksc._state())["order_id"]
    broker["orders"][oid].update(status="filled", filled_qty="40", filled_avg_price="666",
                                 filled_at="2026-12-04T14:30:06Z")
    flat(broker)
    await a_pass(OPEN_05 + timedelta(minutes=5))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["source"] == "mixed"
    assert not alerts(broker, "so far")
