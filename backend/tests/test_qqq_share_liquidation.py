"""ADR-0022 §8, PR C: booking Alpaca's forced liquidation of a pin day's delivered QQQ
shares - one case per row of docs/qqq-share-liquidation-table.md (S1-S12). The pin day
is test_kill_hold_to_expiry's 12-02 call spread: the short call assigned, -100 shares
@ 663, booked shares_open (the reducing side is a buy)."""
from datetime import datetime, timezone

import pytest

from app.broker import ledger
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_kill_hold_to_expiry import KILL_AT, kill_order, pin_day, second_pin_day
from tests.test_qqq_expiry import DEC2, KEY, _trades
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)


def liq(oid, side, filled, price=665.0, status="filled", qty=100, origin="broker",
        submitted="2026-12-03T14:31:00Z", reason="margin_call"):
    """An untagged QQQ stock order (Alpaca's own when origin is 'broker')."""
    return {"id": oid, "client_order_id": f"alpaca-{oid}", "symbol": "QQQ", "side": side,
            "order_class": "simple", "asset_class": "us_equity", "qty": str(qty),
            "filled_qty": str(filled), "filled_avg_price": str(price) if filled else None,
            "status": status, "submitted_at": submitted, "origin": origin,
            "broker_reason": reason if origin == "broker" else None,
            "filled_at": submitted.replace(":00Z", ":02Z") if filled else None}


@pytest.fixture
def untagged(monkeypatch):
    """ledger.broker_share_orders (BACKEND's read): the untagged QQQ orders after a time."""
    book: list[dict] = []

    async def read(after):
        return [o for o in book if datetime.fromisoformat(o["submitted_at"].replace("Z", "+00:00")) > after]
    monkeypatch.setattr(ledger, "broker_share_orders", read, raising=False)
    return book


def flat(state):
    state["positions"] = []                 # the account after Alpaca bought the 100 back


def alerts(state, word="QQQ"):
    return [m for _, m in state["alerts"] if word in m]


def reconcile_alerts(state):
    return alerts(state, "expiry needs reconciliation")


async def assert_unbooked(day=DEC2, lot=-100):
    """Fail closed means nothing moved: the day still shares_open with no share fills,
    the delivered lot's record still open, the P&L as booked at delivery, and the
    ledger still counting the whole lot."""
    row = await store.get_session(KEY, day)
    assert row["status"] == "shares_open"
    assert not row["data"]["expiry"].get("stock_fills")
    assert not row["data"]["expiry"].get("share_close")
    rec = [t for t in await _trades() if t.id == row["data"]["expiry"]["stock_trade_id"]][0]
    assert rec.status == "open" and rec.exit_price is None
    _, shares = await store.expiry_adjustments(KEY, {day})
    assert shares == lot
    return row


@pytest.mark.asyncio
async def test_s1_alpacas_exact_liquidation_settles_the_day(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 60, 665.0), liq("a2", "buy", 40, 666.0)]
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and "liquidated by Alpaca" in row["reason"]
    proof = row["data"]["expiry"]
    assert [(f["order_id"], f["quantity"], f["source"], f["origin"], f["broker_reason"])
            for f in proof["stock_fills"]] == [
        ("a1", 60, "alpaca_liquidation", "broker", "margin_call"),
        ("a2", 40, "alpaca_liquidation", "broker", "margin_call")]
    assert proof["share_close"]["price"] == 665.4 and row["realized_pnl"] == -200.0
    lot = [t for t in await _trades() if t.symbol == "QQQ"][0]
    assert (lot.status, lot.exit_price) == ("closed", 665.4)
    assert any("liquidated by Alpaca" in m for _, m in broker["alerts"])
    assert await expiry.delivered_shares() == []                        # banner clears


@pytest.mark.asyncio
async def test_s2_a_partial_liquidation_alerts_once_and_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60))
    for _ in range(2):
        await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "delivered QQQ shares so far")) == 1


@pytest.mark.asyncio
async def test_s3_an_excess_liquidation_alerts_and_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 150, qty=150))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "beyond the delivered lots")) == 1


@pytest.mark.asyncio
async def test_s4_a_sale_without_the_broker_marker_is_never_booked(broker, monkeypatch, untagged):  # noqa: F811
    """The user's decision: a same-size sale by hand (or by another tool) is not
    Alpaca's liquidation - alert once, never book."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("h1", "buy", 100, origin="client"))
    flat(broker)
    for _ in range(2):
        await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "sold outside the app")) == 1


@pytest.mark.asyncio
async def test_s5_an_account_that_doesnt_match_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    broker["positions"][0]["qty"] = "-50"           # another tool's QQQ on the account
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "the account holds")) == 1


@pytest.mark.asyncio
async def test_s6_an_unreadable_feed_retries_quietly_then_alerts_once(broker, monkeypatch, untagged):  # noqa: F811
    from datetime import timedelta
    await pin_day(broker, monkeypatch)

    async def down(after):
        raise ledger.LedgerIncomplete("orders unreadable")
    monkeypatch.setattr(ledger, "broker_share_orders", down, raising=False)
    monkeypatch.setattr(expiry, "_liq_feed_fail_since", None)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=10))
    assert not alerts(broker, "can't be read")
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=31))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=40))
    assert len(alerts(broker, "can't be read")) == 1
    await assert_unbooked()
    monkeypatch.setattr(expiry, "_liq_feed_fail_since", None)      # a new outage, next day
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1, minutes=31))
    assert len(alerts(broker, "can't be read")) == 2


@pytest.mark.asyncio
async def test_s7_an_order_before_the_expiry_close_is_ignored(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("old", "buy", 100, submitted="2026-12-02T20:30:00Z"))   # 15:30 ET 12-02
    flat(broker)
    before = reconcile_alerts(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert reconcile_alerts(broker) == before


@pytest.mark.asyncio
async def test_s8_a_working_order_waits_without_an_alert(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 40, status="partially_filled"))
    before = reconcile_alerts(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert reconcile_alerts(broker) == before
    untagged[0].update(status="filled", filled_qty="100")
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"


@pytest.mark.asyncio
async def test_s9_a_lot_the_kill_switch_already_booked_is_left_alone(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 100, 665.0)
    await expiry.book_kill_share_sales(KILL_AT)
    untagged.append(liq("a1", "buy", 100))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert [f["source"] for f in row["data"]["expiry"]["stock_fills"]] == ["kill_switch"]
    assert len(alerts(broker, "a double close")) == 1           # both bought the same 100


@pytest.mark.asyncio
async def test_s10_one_order_covering_two_lots_books_both(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged.append(liq("a", "buy", 200, 668.0, qty=200, submitted="2026-12-04T14:31:00Z"))
    flat(broker)

    async def two_lots():
        return {"QQQ": -200}
    monkeypatch.setattr(ledger, "app_net_positions", two_lots)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    a, b = await store.get_session(KEY, DEC2), await store.get_session(KEY, day3)
    assert (a["status"], b["status"]) == ("settled", "settled")
    assert [(f["order_id"], f["quantity"]) for f in b["data"]["expiry"]["stock_fills"]] == [("a", 100)]


@pytest.mark.asyncio
async def test_s11_offsetting_lots_alert_and_book_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch, long_lot=True)
    untagged.append(liq("a", "buy", 100))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert (await store.get_session(KEY, day3))["status"] == "shares_open"
    assert alerts(broker, "offset each other")


@pytest.mark.asyncio
async def test_s12_idempotent_across_passes_and_the_reconcile_loop(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)       # runs it in the loop
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and len(row["data"]["expiry"]["stock_fills"]) == 1
    assert len([m for _, m in broker["alerts"] if "liquidated by Alpaca" in m]) == 1


@pytest.mark.asyncio
async def test_side_an_order_that_grows_the_lot_is_never_matched(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)                  # a short lot: only buys reduce it
    untagged.append(liq("s1", "sell", 100))
    flat(broker)                                        # even with the account flat
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_s7_an_order_before_a_lots_own_close_never_counts_for_that_lot(
        broker, monkeypatch, untagged):  # noqa: F811
    """Two lots (12-02, 12-03): an order of 200 sent on 12-03 before its close can only
    cover the 12-02 lot; the other 100 are beyond what it may cover - nothing books."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged.append(liq("a", "buy", 200, qty=200, submitted="2026-12-03T14:31:00Z"))
    flat(broker)

    async def two_lots():
        return {"QQQ": -200}
    monkeypatch.setattr(ledger, "app_net_positions", two_lots)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, day3))["status"] == "shares_open"
    assert alerts(broker, "beyond the delivered lots")


@pytest.mark.asyncio
async def test_s12_a_quantity_already_booked_is_never_reused(broker, monkeypatch, untagged):  # noqa: F811
    """One order 'a' of 200 covers two lots. The 12-03 lot can't book on the first pass
    (its leg records aren't booked yet); on the next pass it gets the 100 still free in
    'a' - never the whole 200 again (which would read as an excess)."""
    from app.db import base
    from app.db.models import TradeRecord
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged.append(liq("a", "buy", 200, 668.0, qty=200, submitted="2026-12-04T14:31:00Z"))
    flat(broker)

    async def two_lots():
        return {"QQQ": -200}
    monkeypatch.setattr(ledger, "app_net_positions", two_lots)
    leg_id = (await store.get_session(KEY, day3))["data"]["trade_ids"]["sell"]
    async with base.session_scope() as db:
        (await db.get(TradeRecord, leg_id)).status = "open"          # not booked yet
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    assert (await store.get_session(KEY, day3))["status"] == "shares_open"
    async with base.session_scope() as db:
        (await db.get(TradeRecord, leg_id)).status = "closed"

    async def one_lot_left():
        return {"QQQ": -100}
    monkeypatch.setattr(ledger, "app_net_positions", one_lot_left)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    b = await store.get_session(KEY, day3)
    assert b["status"] == "settled"
    assert [(f["order_id"], f["quantity"]) for f in b["data"]["expiry"]["stock_fills"]] == [("a", 100)]
    assert not alerts(broker, "beyond the delivered lots")


@pytest.mark.asyncio
async def test_s2_a_partial_today_and_the_rest_tomorrow_books_once_alerts_once(
        broker, monkeypatch, untagged):  # noqa: F811
    """ARCHITECT: S2 isn't terminal - Alpaca sells 60 today, 40 tomorrow in another
    order: one partial alert, then booked once."""
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, 665.0))
    broker["positions"][0]["qty"] = "-40"
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(hours=1))
    untagged.append(liq("a2", "buy", 40, 667.0, qty=40, submitted="2026-12-04T14:31:00Z"))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1, minutes=5))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled"
    assert [(f["order_id"], f["quantity"]) for f in row["data"]["expiry"]["stock_fills"]] == [
        ("a1", 60), ("a2", 40)]
    assert len(alerts(broker, "delivered QQQ shares so far")) == 1
    assert len(alerts(broker, "liquidated by Alpaca")) == 1


@pytest.mark.asyncio
async def test_a_lot_closed_exactly_by_alpaca_and_the_kill_together_is_booked(
        broker, monkeypatch, untagged):  # noqa: F811
    """The user's 12-19 decision (was "never booked"): Alpaca sells 60, then Kill buys back
    the other 40 (tagged), exactly the lot - booked once as one close, each part at its own
    price and source; no mixed or shortfall alert."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, 665.0))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    for _ in range(2):
        await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and "partly by the kill switch" in row["reason"]
    assert [(f["order_id"], f["quantity"], f["price"], f["source"])
            for f in row["data"]["expiry"]["stock_fills"]] == [
        ("a1", 60, 665.0, "alpaca_liquidation"), ("k1", 40, 666.0, "kill_switch")]
    assert row["data"]["expiry"]["share_close"]["price"] == 665.4
    assert not alerts(broker, "not booked - book it by hand") and not alerts(broker, "40 of 100")
    assert len(alerts(broker, "closed partly by the kill switch and partly by Alpaca")) == 1


@pytest.mark.asyncio
async def test_the_untagged_share_orders_are_kept_whole_once(broker, monkeypatch, untagged, tmp_path):  # noqa: F811
    """ARCHITECT/PM: the broker marker is an assumption until a real sample is seen - every
    untagged QQQ share order after a delivery is kept whole (the raw order JSON), once:
    on the session row and in the evidence file."""
    import json
    await pin_day(broker, monkeypatch)
    monkeypatch.setattr(expiry, "_seen_share_orders", set())
    monkeypatch.setattr(expiry, "_evidence_path", lambda: tmp_path / "evidence.jsonl")
    order = liq("a1", "buy", 60)
    order["extra_field_alpaca_may_send"] = {"nested": True}
    untagged.append(order)
    for _ in range(2):
        await expiry.book_alpaca_share_liquidations(KILL_AT)
    lines = (tmp_path / "evidence.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["order"] == order        # whole, once
    row = await store.get_session(KEY, DEC2)
    assert row["data"]["expiry"]["untagged_share_orders"] == [order]


def test_no_test_writes_the_real_evidence_file(tmp_path):
    """Review finding: the suite once appended its made-up broker orders to the live
    evidence file (conftest's autouse fixture keeps every test off it)."""
    from pathlib import Path

    from app.config import get_settings
    path = expiry._evidence_path()
    assert path.parent == tmp_path
    assert Path(get_settings().history_cache_dir).resolve() not in path.resolve().parents


@pytest.mark.asyncio
async def test_s2_an_order_that_sold_this_lot_nothing_is_no_partial(broker, monkeypatch, untagged):  # noqa: F811
    """Review finding: a canceled, unfilled broker order is no partial sale - and must not
    use up the once-only alert a real partial sale needs later."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("c1", "buy", 0, status="canceled"))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert alerts(broker, "delivered QQQ shares so far") == []
    untagged.append(liq("a1", "buy", 60, submitted="2026-12-03T15:00:00Z"))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert [m for m in alerts(broker, "so far") if "60 of the 100" in m]
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_s5_a_partial_lot_never_blocks_a_whole_one(broker, monkeypatch, untagged):  # noqa: F811
    """Review finding: the 12-02 lot is fully bought back, the 12-03 lot only 60 of 100.
    The account (-40) is the app's -200 less both: 12-02 books, 12-03 waits."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged += [liq("a", "buy", 100, 668.0, submitted="2026-12-04T14:31:00Z"),
                 liq("b", "buy", 60, 669.0, qty=60, submitted="2026-12-04T14:35:00Z")]
    broker["positions"] = [{"symbol": "QQQ", "qty": "-40", "side": "short",
                            "asset_class": "us_equity"}]

    async def two_lots():
        return {"QQQ": -200}
    monkeypatch.setattr(ledger, "app_net_positions", two_lots)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    a, b = await store.get_session(KEY, DEC2), await store.get_session(KEY, day3)
    assert (a["status"], b["status"]) == ("settled", "shares_open")
    assert alerts(broker, "the account holds") == []
    assert [m for m in alerts(broker, "so far") if "60 of the 100" in m]


@pytest.mark.asyncio
async def test_s6_a_recovered_feed_restarts_the_30_minutes(broker, monkeypatch, untagged):  # noqa: F811
    """Two 20-minute outages with a good read between are not one 40-minute outage."""
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    monkeypatch.setattr(expiry, "_liq_feed_fail_since", None)
    good = ledger.broker_share_orders

    async def down(after):
        raise ledger.LedgerIncomplete("orders unreadable")
    monkeypatch.setattr(ledger, "broker_share_orders", down, raising=False)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=20))
    monkeypatch.setattr(ledger, "broker_share_orders", good, raising=False)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=25))
    monkeypatch.setattr(ledger, "broker_share_orders", down, raising=False)
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=30))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=50))
    assert not alerts(broker, "can't be read")


@pytest.mark.asyncio
async def test_review_1_a_kill_and_alpaca_overshoot_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    """CODE REVIEWER's blocker: the kill buys back 40 (then cancels), Alpaca buys 100 -
    140 against a lot of 100, the account +40. Nothing books: the lot is mixed, and
    Alpaca's 40 beyond the 60 the kill left alert as an excess (the lot itself adds up,
    but the overshoot means nothing is booked)."""
    await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, status="canceled")
    untagged.append(liq("a1", "buy", 100, 665.0))
    broker["positions"] = [{"symbol": "QQQ", "qty": "40", "side": "long", "asset_class": "us_equity"}]
    for _ in range(2):
        await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "Alpaca liquidated 40 QQQ shares beyond")) == 1


@pytest.mark.asyncio
async def test_review_2_alpaca_selling_again_after_its_booking_alerts(broker, monkeypatch, untagged):  # noqa: F811
    """A second broker sale after the lot was booked closed is a double close."""
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    untagged.append(liq("a2", "buy", 100, submitted="2026-12-04T14:31:00Z"))
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "long", "asset_class": "us_equity"}]
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1, minutes=5))
    assert len(alerts(broker, "Alpaca liquidated 100 QQQ shares beyond")) == 1
    assert "double close" in alerts(broker, "beyond")[0]
    assert len((await store.get_session(KEY, DEC2))["data"]["expiry"]["stock_fills"]) == 1


@pytest.mark.asyncio
async def test_review_2_a_kill_after_alpacas_booking_alerts(broker, monkeypatch, untagged):  # noqa: F811
    """Alpaca's sale booked (S1); a kill switch sale of the same shares afterwards has
    no open lot to book against: alert, never silent."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    broker["orders"]["k1"] = kill_order("k1", "buy", 100, 666.0)
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    assert len(alerts(broker, "kill switch traded 100 QQQ shares after the delivered lots")) == 1


@pytest.mark.asyncio
async def test_review_2_an_old_closed_lot_is_no_longer_watched(broker, monkeypatch, untagged):  # noqa: F811
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    untagged.append(liq("a2", "buy", 100, submitted="2026-12-04T14:31:00Z"))
    await expiry.book_alpaca_share_liquidations(
        KILL_AT + timedelta(days=expiry.SETTLED_WATCH_DAYS, hours=1))
    assert not alerts(broker, "beyond")


@pytest.mark.asyncio
async def test_review_3_a_hand_sale_beside_a_partial_never_promises_a_booking(
        broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 60), liq("h1", "buy", 40, qty=40, origin="client",
                                             submitted="2026-12-03T14:40:00Z")]
    flat(broker)
    for _ in range(2):
        await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "40 QQQ shares were sold outside the app (no Alpaca "
                              "liquidation marker), besides Alpaca's 60")) == 1
    assert not alerts(broker, "so far")


@pytest.mark.asyncio
async def test_review_3_hand_sales_go_to_the_lots_oldest_first_once(broker, monkeypatch, untagged):  # noqa: F811
    """S4's count is what reached THIS lot: hand sales are given to the lots oldest
    first, each share once (h1 before 12-03's close can only be 12-02's)."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged += [liq("h1", "buy", 30, qty=30, origin="client", submitted="2026-12-03T14:40:00Z"),
                 liq("h2", "buy", 20, qty=20, origin="client", submitted="2026-12-04T14:40:00Z")]
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    texts = alerts(broker, "sold outside the app")
    assert len(texts) == 1 and texts[0].startswith(f"QQQ spread {DEC2} ") and "50 QQQ shares" in texts[0]
    untagged.append(liq("h3", "buy", 70, qty=70, origin="client", submitted="2026-12-04T14:50:00Z"))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    texts = alerts(broker, "sold outside the app")
    assert any(m.startswith(f"QQQ spread {day3} ") and "20 QQQ shares" in m for m in texts)


@pytest.mark.asyncio
async def test_review_4_a_moving_account_alerts_once(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    for qty in ("-50", "-30", "-10"):
        broker["positions"][0]["qty"] = qty
        await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "the account holds")) == 1


@pytest.mark.asyncio
async def test_review_5_a_ledger_that_refuses_a_booking_alerts_at_once(broker, monkeypatch, untagged):  # noqa: F811
    """Not a feed outage: the real cause, at once, and never the 30-minute retry text."""
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    monkeypatch.setattr(expiry, "_liq_feed_fail_since", None)

    async def refuse(**kw):
        raise store.ShareLiquidationLedgerError("recorded QQQ liquidation (150) of 2026-12-02 "
                                                "exceeds the delivered lot (-100)", DEC2)
    monkeypatch.setattr(ledger, "app_net_positions", refuse)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert len(alerts(broker, "the ledger refuses a booked QQQ share liquidation")) == 1
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(minutes=45))
    assert not alerts(broker, "can't be read")
    assert len(alerts(broker, "the ledger refuses")) == 1
    assert issubclass(store.ShareLiquidationLedgerError, ledger.LedgerIncomplete)


@pytest.mark.asyncio
async def test_review_6_an_order_without_a_price_is_never_booked(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    o = liq("a1", "buy", 100)
    o["filled_avg_price"] = None
    untagged.append(o)
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert len(alerts(broker, "has fills but no price or time")) == 1


@pytest.mark.asyncio
async def test_review_6_a_multi_leg_or_option_order_is_never_a_share_sale(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    m = liq("m1", "buy", 100)
    m["order_class"] = "mleg"
    o = liq("o1", "buy", 100)
    o["asset_class"] = "us_option"
    untagged += [m, o]
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()


def test_the_texts_about_delivered_shares_send_the_user_to_alpaca():
    """The Emergency stop button is gone: no text may promise that the app closes them."""
    assert store.shares_advice(100) == (
        "The app doesn't sell them. Sell them at Alpaca; Alpaca may also sell them itself. "
        "The app books that when it matches exactly. A sale by hand isn't booked yet.")
    assert store.shares_advice(-100) == (
        "The app doesn't buy them back. Buy them back at Alpaca; Alpaca may also buy them back "
        "itself. The app books that when it matches exactly. A purchase by hand isn't booked yet.")
    assert store.shares_advice(0).startswith("The app doesn't close them. Close them at Alpaca;")
    for n in (100, -100):
        assert store.shares_advice(n) in expiry._lot_message(n, DEC2)


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes, side", [((100,), 1), ((-100, -200), -1), ((100, -100), 0)])
async def test_the_banner_names_the_right_side(monkeypatch, sizes, side):
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

    async def lots():
        return [{"quantity": n, "session_date": "2026-12-02"} for n in sizes]
    monkeypatch.setattr(expiry, "delivered_shares", lots)
    [notice] = await QqqCreditSpreadStrategy().notices()
    assert store.shares_advice(side) in notice["text"] and "Kill" not in notice["text"]


def test_no_text_for_the_user_promises_what_the_removed_button_did():
    import re
    from pathlib import Path
    app = Path(expiry.__file__).parents[2]
    old = re.compile(r"kill switch sells|Kill sells|[Kk]ill and closes|Kill, closes|Kill doesn't work"
                     r"|, or Kill|Kill switch and flattens")
    found = [f"{p.name}: {line.strip()}" for p in app.rglob("*.py")
             for line in p.read_text().splitlines() if old.search(line) and '"' in line and '"""' not in line]
    assert not found, found


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [1, 2])
async def test_review_m38_each_test_starts_with_no_seen_orders(broker, monkeypatch, untagged, run):  # noqa: F811
    """The same order id in two tests: each keeps it as evidence on its own row (the
    seen-order set never carries over from an earlier test)."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("same-id", "buy", 60))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert [o["id"] for o in row["data"]["expiry"]["untagged_share_orders"]] == ["same-id"]


@pytest.mark.asyncio
async def test_review_m40_an_unfilled_hand_order_is_no_hand_sale(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("h0", "buy", 0, status="canceled", origin="client"))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert not alerts(broker, "sold outside the app")


@pytest.mark.asyncio
async def test_review_m41_the_share_order_read_is_bounded_by_the_time(monkeypatch):
    """ledger.broker_share_orders asks Alpaca only for orders after the lots' close."""
    seen = {}

    async def page(status, **kw):
        seen.update(kw, status=status)
        return [], None, None
    monkeypatch.setattr(ledger, "_page_orders", page)
    after = datetime(2026, 12, 2, 21, 0, tzinfo=timezone.utc)
    assert await ledger.broker_share_orders(after) == []
    assert seen == {"status": "all", "account_symbol": "QQQ", "after": after.isoformat()}


def kill_at(oid, filled, qty, status="filled", when="2026-12-04T15:30:00Z", price=666.0):
    o = kill_order(oid, "buy", filled, price, status=status, qty=qty)
    o.update(submitted_at=when, filled_at=when.replace(":00Z", ":02Z") if filled else None)
    return o


async def net(monkeypatch, qqq):
    async def fake(**kw):
        return {"QQQ": qqq}
    monkeypatch.setattr(ledger, "app_net_positions", fake)


@pytest.mark.asyncio
async def test_round2_r01_a_partial_kill_is_the_oldest_lots_only(broker, monkeypatch, untagged):  # noqa: F811
    """One netted kill of 200 fills 60 then cancels; Alpaca buys 140; the account is flat.
    12-02 = kill 60 + Alpaca 40, exactly the lot (the user's 12-19 decision: booked as one
    close); 12-03 = Alpaca 100 - booked."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_at("k1", 60, 200, status="canceled")
    untagged.append(liq("a1", "buy", 140, qty=140, submitted="2026-12-04T14:31:00Z"))
    flat(broker)
    await net(monkeypatch, -140)                     # the kill's 60 are tagged: netted
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    a = await store.get_session(KEY, DEC2)
    assert a["status"] == "settled"
    assert sorted((f["order_id"], f["quantity"], f["source"])
                  for f in a["data"]["expiry"]["stock_fills"]) == [
        ("a1", 40, "alpaca_liquidation"), ("k1", 60, "kill_switch")]
    b = await store.get_session(KEY, day3)
    assert b["status"] == "settled"
    assert [(f["order_id"], f["quantity"]) for f in b["data"]["expiry"]["stock_fills"]] == [("a1", 100)]
    assert not alerts(broker, "beyond") and not alerts(broker, "book it by hand")
    assert not alerts(broker, "kill switch order(s)")    # settled before the kill matcher


@pytest.mark.asyncio
async def test_round2_n06_a_kill_quantity_booked_on_a_closed_lot_isnt_offered_again(
        broker, monkeypatch, untagged):  # noqa: F811
    """The kill's 100 (of a netted 200) closed 12-02; Alpaca then buys 12-03's 100: the
    kill's booked 100 is used, so 12-03 is Alpaca's alone - booked."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_at("k1", 100, 200, status="canceled")
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    untagged.append(liq("a1", "buy", 100, submitted="2026-12-04T15:40:00Z"))
    flat(broker)
    await net(monkeypatch, -100)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, day3))["status"] == "settled"


@pytest.mark.asyncio
async def test_round2_r17_an_old_lots_ledger_refusal_is_still_alerted(broker, monkeypatch, untagged):  # noqa: F811
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"

    async def refuse(**kw):
        raise store.ShareLiquidationLedgerError("recorded QQQ liquidation (150) of 2026-12-02 "
                                                "exceeds the delivered lot (-100)", DEC2)
    monkeypatch.setattr(ledger, "app_net_positions", refuse)
    await expiry.book_alpaca_share_liquidations(
        KILL_AT + timedelta(days=expiry.SETTLED_WATCH_DAYS + 3))
    assert len(alerts(broker, "the ledger refuses a booked QQQ share liquidation")) == 1
    assert alerts(broker, "the ledger refuses")[0].startswith(f"QQQ spread {DEC2} ")


@pytest.mark.asyncio
async def test_round2_s15_the_exceeds_refusal_names_its_day(broker, monkeypatch):  # noqa: F811
    from app.db import base
    from app.db.models import QqqSpreadSession
    async with base.session_scope() as db:
        db.add(QqqSpreadSession(strategy_key=KEY, session_date=DEC2, status="settled", data={
            "expiry": {"status": "confirmed", "shares": -100, "legs": {},
                       "stock_fills": [{"order_id": "a1", "quantity": 150,
                                        "source": "alpaca_liquidation"}]}}))
    with pytest.raises(store.ShareLiquidationLedgerError) as err:
        await store.expiry_adjustments(KEY, {DEC2})
    assert err.value.session_date == DEC2


@pytest.mark.asyncio
async def test_round2_n12_a_mixed_lot_never_blocks_a_whole_one(broker, monkeypatch, untagged):  # noqa: F811
    """12-02: kill 40 + Alpaca 60, exactly the lot (booked as one close); 12-03: Alpaca 100;
    the account is flat."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_at("k1", 40, 40)
    untagged += [liq("a1", "buy", 60, qty=60), liq("b1", "buy", 100, submitted="2026-12-04T14:31:00Z")]
    flat(broker)
    await net(monkeypatch, -160)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    a, b = await store.get_session(KEY, DEC2), await store.get_session(KEY, day3)
    assert sorted((f["order_id"], f["quantity"], f["source"])
                  for f in a["data"]["expiry"]["stock_fills"]) == [
        ("a1", 60, "alpaca_liquidation"), ("k1", 40, "kill_switch")]
    assert [(f["order_id"], f["quantity"]) for f in b["data"]["expiry"]["stock_fills"]] == [("b1", 100)]
    assert not alerts(broker, "the account holds")


@pytest.mark.asyncio
async def test_round2_n28_a_hand_sold_lot_never_blocks_a_whole_one(broker, monkeypatch, untagged):  # noqa: F811
    """12-02: Alpaca 60 + 40 by hand (S4); 12-03: Alpaca 100; the account is flat."""
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    untagged += [liq("a1", "buy", 60, qty=60),
                 liq("h1", "buy", 40, qty=40, origin="client", submitted="2026-12-03T14:40:00Z"),
                 liq("b1", "buy", 100, submitted="2026-12-04T14:31:00Z")]
    flat(broker)
    await net(monkeypatch, -200)                     # a hand sale is untagged: not netted
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked(DEC2)
    assert (await store.get_session(KEY, day3))["status"] == "settled"
    assert len(alerts(broker, "40 QQQ shares were sold outside the app")) == 1


@pytest.mark.asyncio
async def test_round2_no_double_close_when_the_account_agrees(broker, monkeypatch, untagged):  # noqa: F811
    """Alpaca buys in another tool's QQQ short after the app's lot was booked closed:
    the account still equals the app's ledger - not the app's double close."""
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    untagged.append(liq("a2", "buy", 100, submitted="2026-12-04T14:31:00Z"))
    await expiry.book_alpaca_share_liquidations(KILL_AT + timedelta(days=1))
    assert not alerts(broker, "double close")


@pytest.mark.asyncio
async def test_round3_q03b_a_kill_after_alpacas_booking_alerts_even_when_ledger_agrees(
        broker, monkeypatch, untagged):  # noqa: F811
    """Alpaca's sale booked; the kill then buys 100 more: account +100 and app_net +100
    agree (the kill is tagged), but the app holds shares with every lot closed - S14."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    broker["orders"]["k1"] = kill_order("k1", "buy", 100, 666.0)
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "long", "asset_class": "us_equity"}]
    await net(monkeypatch, 100)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert len(alerts(broker, "kill switch traded 100 QQQ shares after the delivered lots")) == 1


@pytest.mark.asyncio
async def test_round3_n35_a_ledger_refusal_resets_the_feed_timer(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    monkeypatch.setattr(expiry, "_liq_feed_fail_since", KILL_AT)

    async def refuse(**kw):
        raise store.ShareLiquidationLedgerError("refused", DEC2)
    monkeypatch.setattr(ledger, "app_net_positions", refuse)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert expiry._liq_feed_fail_since is None


@pytest.mark.asyncio
async def test_round3_n23_a_closed_lot_is_watched_to_the_end_of_the_window(broker, monkeypatch, untagged):  # noqa: F811
    from datetime import timedelta
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    untagged.append(liq("a2", "buy", 100, submitted="2026-12-04T14:31:00Z"))
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "long", "asset_class": "us_equity"}]
    await expiry.book_alpaca_share_liquidations(
        KILL_AT + timedelta(days=expiry.SETTLED_WATCH_DAYS - 0.5))
    assert len(alerts(broker, "a double close")) == 1


@pytest.mark.asyncio
async def test_round3_n14_an_unpriced_order_gives_the_lot_nothing(broker, monkeypatch, untagged):  # noqa: F811
    """a1 (60, priced) then a2 (40, no price): the lot gets neither - no partial alert,
    both left as an excess."""
    await pin_day(broker, monkeypatch)
    a2 = liq("a2", "buy", 40, qty=40, submitted="2026-12-03T14:40:00Z")
    a2["filled_avg_price"] = None
    untagged += [liq("a1", "buy", 60, qty=60), a2]
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    await assert_unbooked()
    assert not alerts(broker, "so far")
    assert len(alerts(broker, "Alpaca liquidated 100 QQQ shares beyond")) == 1
