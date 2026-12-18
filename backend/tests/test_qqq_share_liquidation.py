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
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert len(alerts(broker, "delivered QQQ shares so far")) == 1


@pytest.mark.asyncio
async def test_s3_an_excess_liquidation_alerts_and_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 150, qty=150))
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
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
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert len(alerts(broker, "sold outside the app")) == 1


@pytest.mark.asyncio
async def test_s5_an_account_that_doesnt_match_books_nothing(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 100))
    broker["positions"][0]["qty"] = "-50"           # another tool's QQQ on the account
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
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
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_s7_an_order_before_the_expiry_close_is_ignored(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("old", "buy", 100, submitted="2026-12-02T20:30:00Z"))   # 15:30 ET 12-02
    flat(broker)
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert not alerts(broker, "Alpaca liquidated")


@pytest.mark.asyncio
async def test_s8_a_working_order_waits_without_an_alert(broker, monkeypatch, untagged):  # noqa: F811
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 40, status="partially_filled"))
    await expiry.book_alpaca_share_liquidations(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert not alerts(broker, "Alpaca liquidated")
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
async def test_a_lot_closed_partly_by_alpaca_and_partly_by_the_kill_is_never_booked(
        broker, monkeypatch, untagged):  # noqa: F811
    """ARCHITECT: Alpaca sells 60, then Kill buys back the other 40 (tagged): neither
    matcher sees the whole lot - each alerts once, nothing is booked (a human books it)."""
    await pin_day(broker, monkeypatch)
    untagged.append(liq("a1", "buy", 60, 665.0))
    broker["orders"]["k1"] = kill_order("k1", "buy", 40, 666.0, qty=40)
    flat(broker)
    for _ in range(2):
        await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert len(alerts(broker, "delivered QQQ shares so far")) == 1
    assert len([m for _, m in broker["alerts"] if "kill switch" in m and "40 of 100" in m]) == 1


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
