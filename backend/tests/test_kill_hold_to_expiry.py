"""The kill switch on a QQQ hold-to-expiry day (ADR-0022; the PM's three kill gaps).

1. Between the 16:00 close and the runner's 16:04 pass the day's row is still "open". A
   kill then must send nothing for contracts past their last session (they can't trade),
   and must not fail on them: whether Alpaca still lists them or already dropped them.
   After the expiry window (09:30 ET next session day) an unbooked leg fails closed again.
2. The ledger close after a kill must leave those legs' TradeRecords open, so the morning
   expiry reconciler can still book the day.
3. The kill switch sells (or buys back) a pin day's delivered QQQ lot at market, the one
   time the app trades shares, and books that sale: the lot closes at its fills, the day
   settles with the options' plus the shares' P&L, exact quantity only.
"""
from datetime import datetime, timezone

import pytest

from app.broker import orders
from app.engine.worker import close_open_trades
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_awaiting_expiry import PAST_0930, _at
from tests.test_qqq_expiry import (AFTER_DEC2, C663, C664, DEC2, KEY, _nta, _session, _stock,
                                   _trades)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

AT_1602 = datetime(2026, 12, 2, 21, 2, tzinfo=timezone.utc)      # 16:02 ET on 12-02
LISTED = [{"symbol": C663, "qty": "-1", "side": "short", "asset_class": "us_option"},
          {"symbol": C664, "qty": "1", "side": "long", "asset_class": "us_option"}]


async def open_at_the_close(state):
    """The runner's row before its 16:04 pass: still "open", legs held to expiry."""
    return await _session(state, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                          status="open", reason=None)


@pytest.mark.asyncio
async def test_kill_after_the_bell_sends_nothing_while_alpaca_still_lists_the_legs(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    msg = await orders.flatten_all()                     # no "Flatten incomplete"
    assert broker["writes"] == []                        # no market close after the bell
    assert f"{orders.CLASSIFYING}: {C663} x1, {C664} x1 (past the close, nothing sent)" in msg
    assert msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_kill_after_the_bell_defers_when_alpaca_already_dropped_the_legs(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = []                             # not "account position differs: 0"
    msg = await orders.flatten_all()
    assert broker["writes"] == []
    assert "awaiting broker expiry booking" in msg and msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_routing_off_kill_after_the_bell_reports_the_held_legs(broker, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    msg = await orders.flatten_all()
    assert orders.CLASSIFYING in msg and msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_an_unbooked_leg_after_the_expiry_window_still_fails_closed(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, PAST_0930)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    with pytest.raises(RuntimeError, match="Flatten incomplete") as err:
        await orders.flatten_all()
    assert "past the close, not booked by the broker's expiry activities; nothing sent" in str(err.value)
    assert broker["writes"] == []                        # still never traded


@pytest.mark.asyncio
async def test_kill_leaves_the_legs_open_for_the_morning_expiry_booking(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    sess = await open_at_the_close(broker)
    await close_open_trades()                            # the kill's ledger close at 16:02
    assert [(t.symbol, t.status, t.pnl) for t in await _trades()] == [
        (C663, "open", None), (C664, "open", None)]

    # The next morning the broker's activities post and the reconciler books the day.
    _at(monkeypatch, AFTER_DEC2)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]
    out = await expiry.reconcile_qqq_expiry(await store.get_session(KEY, DEC2), now=AFTER_DEC2)
    assert out["status"] == "settled" and out["realized_pnl"] == -60.0
    assert {t.status for t in await _trades()} == {"closed"}
    assert sess["id"] == out["id"]


@pytest.mark.asyncio
async def test_kill_before_the_close_still_closes_the_records(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, datetime(2026, 12, 2, 20, 58, tzinfo=timezone.utc))   # 15:58 ET
    await open_at_the_close(broker)
    assert await close_open_trades() == 0                # the ledger is unknown: keep them
    assert await close_open_trades(ledger_held=set()) == 2           # proven flat
    assert {t.status for t in await _trades()} == {"closed"}


@pytest.mark.asyncio
async def test_kill_after_1604_keeps_an_expiry_pending_days_legs_open(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, datetime(2026, 12, 3, 1, tzinfo=timezone.utc))       # 20:00 ET on 12-02
    sess = await open_at_the_close(broker)
    sess["status"], sess["reason"] = "expiry_pending", "held to expiry"
    sess["data"]["held_to_expiry"] = {"kind": "itm"}
    await store.save(sess)
    assert await close_open_trades() == 0
    assert {t.status for t in await _trades()} == {"open"}


@pytest.mark.asyncio
async def test_kill_keeps_a_shares_open_lot_open_for_its_booking(broker, monkeypatch):  # noqa: F811
    """KH4: the kill sells the delivered shares; the QQQ booking (PR C) closes the lot
    from that sale's fills, so the ledger close must not close it with pnl None."""
    from app.db import base
    from app.db.models import TradeRecord
    _at(monkeypatch, AFTER_DEC2)
    sess = await open_at_the_close(broker)
    async with base.session_scope() as db:
        lot = TradeRecord(strategy_key=KEY, symbol="QQQ", side="sell", quantity=100.0,
                          entry_price=663.0, status="open", transmitted=True)
        db.add(lot)
        await db.flush()
        lot_id = lot.id
    sess["status"] = "shares_open"
    sess["data"]["expiry"] = {"status": "confirmed", "shares": -100, "stock_trade_id": lot_id}
    await store.save(sess)
    await close_open_trades()
    lots = [t for t in await _trades() if t.symbol == "QQQ"]
    assert [(t.id, t.status, t.pnl) for t in lots] == [(lot_id, "open", None)]


@pytest.mark.asyncio
async def test_after_1604_the_note_says_it_waits_for_the_broker_booking(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, datetime(2026, 12, 3, 1, tzinfo=timezone.utc))       # 20:00 ET on 12-02
    sess = await open_at_the_close(broker)
    sess["status"], sess["reason"] = "expiry_pending", "held to expiry"
    await store.save(sess)
    broker["positions"] = list(LISTED)
    msg = await orders.flatten_all()
    assert f"{orders.PAST_CLOSE}: {C663} x1" in msg and orders.CLASSIFYING not in msg
    assert broker["writes"] == []


# --- 3. the kill switch's sale of a pin day's delivered shares --------------------
from app.broker import ledger  # noqa: E402
from tests.test_qqq_expiry import _nta as nta  # noqa: E402,F811

KILL_AT = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)      # 10:30 ET on 12-03


async def pin_day(state, monkeypatch):
    """12-02 call spread 663/664: the short call assigned (-100 shares @ 663), the long
    expired. Booked shares_open with the legs closed (+80 and -40)."""
    _at(monkeypatch, AFTER_DEC2)
    sess = await open_at_the_close(state)
    state["activities"] += [nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                            nta("OPEXP", C664, -1, "exp", DEC2)]
    state["positions"] = [{"symbol": "QQQ", "qty": "-100", "side": "short",
                           "avg_entry_price": "663", "asset_class": "us_equity"}]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["status"] == "shares_open" and await ledger.app_net_positions() == {"QQQ": -100}
    _at(monkeypatch, KILL_AT)
    return out


def kill_order(oid, side, filled, price=665.0, status="filled", qty=100):
    from app.broker import alpaca_client as ac
    return {"id": oid, "client_order_id": ac.tag(f"flatten-QQQ-{oid}"), "symbol": "QQQ", "side": side,
            "order_class": "simple", "asset_class": "us_equity", "qty": str(qty),
            "filled_qty": str(filled), "filled_avg_price": str(price) if filled else None,
            "status": status, "submitted_at": "2026-12-03T15:30:00Z",
            "filled_at": "2026-12-03T15:30:02Z" if filled else None}


@pytest.mark.asyncio
async def test_flatten_buys_back_only_the_apps_short_lot(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["positions"][0]["qty"] = "-150"             # 50 more short shares are not the app's
    with pytest.raises(RuntimeError):                   # the broker double refuses writes
        await orders.flatten_all()
    assert [(m, p, j["symbol"], j["qty"], j["side"], j["type"], j["time_in_force"])
            for m, p, j in broker["writes"]] == [
        ("POST", "/v2/orders", "QQQ", "100", "buy", "market", "day")]
    assert "extended_hours" not in broker["writes"][0][2]


@pytest.mark.asyncio
async def test_a_filled_kill_sale_settles_the_day_once(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 60, 665.0)
    broker["orders"]["k2"] = kill_order("k2", "buy", 40, 666.0)
    broker["orders"]["x"] = kill_order("x", "sell", 0, status="canceled")   # wrong side: ignored
    await expiry.book_kill_share_sales(KILL_AT)
    await expiry.book_kill_share_sales(KILL_AT)                    # idempotent
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled"
    proof = row["data"]["expiry"]
    assert [(f["order_id"], f["quantity"], f["source"]) for f in proof["stock_fills"]] == [
        ("k1", 60, "kill_switch"), ("k2", 40, "kill_switch")]
    # 100 short @ 663 covered @ 665.40 avg: -240; legs +80 - 40.
    assert proof["share_close"]["price"] == 665.4 and proof["share_close"]["pnl"] == -240.0
    assert row["realized_pnl"] == -200.0 and "sold by the kill switch" in row["reason"]
    lot = [t for t in await _trades() if t.symbol == "QQQ"][0]
    assert (lot.status, lot.exit_price, lot.pnl) == ("closed", 665.4, -240.0)
    assert not any("kill switch" in m for _, m in broker["alerts"])
    assert sess["id"] == row["id"]
    # Tagged fills already net the shares in the ledger: no double count.
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_a_working_kill_order_waits_and_a_final_short_sale_alerts_once(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["orders"]["k1"] = kill_order("k1", "buy", 30, status="partially_filled")
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    assert not any("kill switch" in m for _, m in broker["alerts"])
    broker["orders"]["k1"]["status"] = "canceled"                 # final, 70 never bought
    await expiry.book_kill_share_sales(KILL_AT)
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)      # the retry pass: same alert
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    kills = [m for _, m in broker["alerts"] if "kill switch" in m]
    assert len(kills) == 1
    assert "order(s) canceled: bought back 30 of 100 delivered QQQ shares; 70 still open" in kills[0]


@pytest.mark.asyncio
async def test_the_ledger_close_keeps_the_lot_until_the_sale_books(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    await close_open_trades()
    lot = [t for t in await _trades() if t.symbol == "QQQ"][0]
    assert (lot.status, lot.pnl) == ("open", None)


@pytest.mark.asyncio
async def test_a_sale_that_grows_a_short_lot_is_never_matched(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["orders"]["s"] = kill_order("s", "sell", 100)          # same size, wrong side
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_the_kill_endpoint_books_the_share_sale_before_the_ledger_close(monkeypatch):
    from app.routers import dashboard
    calls = []

    class Report:
        fully_flat = flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {"fully_flat": True}

    async def kill_all(flatten=None):
        return Report()

    async def none(*a, **k):
        return None

    async def booked(*a, **k):
        calls.append("book")

    async def closed(*a, **k):
        calls.append("close")
        return 0

    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    async def nothing_held(**k):
        return {}

    monkeypatch.setattr(dashboard, "_index_legs_still_held", nothing_held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    monkeypatch.setattr(expiry, "book_kill_share_sales", booked)
    await dashboard.kill_switch()
    assert calls == ["book", "close"]


@pytest.mark.asyncio
async def test_a_cash_settled_leg_past_its_close_is_still_closed_by_the_kill(broker, monkeypatch):  # noqa: F811
    """XSP's runner books its own settlement value: only physically settled legs stay open."""
    from app.db import base
    from app.db.models import TradeRecord
    _at(monkeypatch, AFTER_DEC2)
    async with base.session_scope() as db:
        db.add(TradeRecord(strategy_key="xsp_iron_fly", symbol="XSP261202C00680000", side="sell",
                           quantity=1.0, entry_price=1.0, status="open", transmitted=True))
    assert await close_open_trades() == 1



# --- CODE REVIEWER round 1 on 6edb4a7 ------------------------------------------------
from app.broker import alpaca_client as ac  # noqa: E402
from tests.test_qqq_expiry import _mleg  # noqa: E402


@pytest.mark.asyncio
async def test_partial_then_canceled_with_no_fill_time_books_after_a_second_kill(
        broker, monkeypatch):  # noqa: F811
    """Blocker 1: Alpaca leaves filled_at null on a partly filled order canceled later.
    Kill #1 buys 30 and is canceled; kill #2 buys 70: the lot books from both."""
    await pin_day(broker, monkeypatch)
    first = kill_order("k1", "buy", 30, 664.0, status="canceled")
    first.update(filled_at=None, updated_at="2026-12-03T15:31:00Z")
    broker["orders"]["k1"] = first
    await expiry.book_kill_share_sales(KILL_AT)
    alerts = [m for _, m in broker["alerts"] if "kill switch" in m]
    assert len(alerts) == 1 and "70 still open" in alerts[0]
    second = kill_order("k2", "buy", 70, 666.0)
    second["submitted_at"] = "2026-12-03T15:40:00Z"
    broker["orders"]["k2"] = second
    await expiry.reconcile_pending_qqq_expiries(now=KILL_AT)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled"
    assert [(f["order_id"], f["quantity"], f["time"]) for f in row["data"]["expiry"]["stock_fills"]] == [
        ("k1", 30, "2026-12-03T15:31:00Z"), ("k2", 70, "2026-12-03T15:30:02Z")]
    assert row["data"]["expiry"]["share_close"]["price"] == 665.4


@pytest.mark.asyncio
async def test_a_booking_error_alerts_and_does_not_stop_the_pass(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    bad = kill_order("k1", "buy", 100)
    bad.update(filled_at=None, updated_at=None, submitted_at="2026-12-03T15:30:00Z",
               filled_avg_price=None)
    broker["orders"]["k1"] = bad
    await expiry.book_kill_share_sales(KILL_AT)                  # no exception
    assert any("share sale not booked" in m for _, m in broker["alerts"])
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


async def second_pin_day(state, monkeypatch, *, long_lot=False):
    """A second shares_open day (12-03), booked directly: its own lot and closed legs."""
    from app.db import base
    from app.db.models import TradeRecord
    day = DEC2.replace(day=3)
    sess = await store.create_session(KEY, day, status="open")
    async with base.session_scope() as db:
        rows = [TradeRecord(strategy_key=KEY, symbol=sym, side=side, quantity=1.0, entry_price=px,
                            exit_price=0.0, pnl=pnl, status="closed", transmitted=True)
                for sym, side, px, pnl in (("QQQ261203C00670000", "sell", 0.5, 50.0),
                                           ("QQQ261203C00671000", "buy", 0.2, -20.0))]
        lot = TradeRecord(strategy_key=KEY, symbol="QQQ", side="buy" if long_lot else "sell",
                          quantity=100.0, entry_price=670.0, status="open", transmitted=True)
        db.add_all([*rows, lot])
        await db.flush()
        ids = {"sell": rows[0].id, "buy": rows[1].id}
        lot_id = lot.id
    sess["data"].update(trade_ids=ids)
    sess["data"]["expiry"] = {"status": "confirmed", "shares": 100 if long_lot else -100,
                              "stock_trade_id": lot_id, "legs": {},
                              "booked_at": "2026-12-03T15:10:00+00:00"}
    sess["status"] = "shares_open"
    async with base.session_scope() as db:
        from app.db.models import QqqSpreadSession
        row = await db.get(QqqSpreadSession, sess["id"])
        row.status, row.data = "shares_open", sess["data"]
    return day


@pytest.mark.asyncio
async def test_one_netted_kill_order_is_allocated_across_two_short_lots(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch)
    broker["orders"]["k"] = kill_order("k", "buy", 200, 668.0, qty=200)
    await expiry.book_kill_share_sales(KILL_AT)
    a, b = await store.get_session(KEY, DEC2), await store.get_session(KEY, day3)
    assert (a["status"], b["status"]) == ("settled", "settled")
    assert [(f["order_id"], f["quantity"]) for f in a["data"]["expiry"]["stock_fills"]] == [("k", 100)]
    assert [(f["order_id"], f["quantity"]) for f in b["data"]["expiry"]["stock_fills"]] == [("k", 100)]
    assert not any("kill switch" in m for _, m in broker["alerts"])


@pytest.mark.asyncio
async def test_offsetting_long_and_short_lots_alert_and_book_nothing(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    day3 = await second_pin_day(broker, monkeypatch, long_lot=True)
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, day3))["status"] == "shares_open"
    assert sum("offset each other" in m for _, m in broker["alerts"]) == 2


@pytest.mark.asyncio
async def test_a_long_lot_books_from_a_sell(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, KILL_AT)
    day3 = await second_pin_day(broker, monkeypatch, long_lot=True)
    broker["orders"]["k"] = kill_order("k", "sell", 100, 672.0)
    await expiry.book_kill_share_sales(KILL_AT)
    row = await store.get_session(KEY, day3)
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["pnl"] == 200.0
    assert row["realized_pnl"] == 230.0                         # legs +50 - 20


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"submitted_at": "2026-12-03T15:00:00Z"},       # before the delivery was booked
    {"order_class": "mleg"},                         # an options order
    {"symbol": "QQQ261202C00663000"},                # not the stock
])
async def test_the_matcher_ignores_orders_that_are_not_the_kill_sale(broker, monkeypatch, change):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    sess_booked = sess["data"]["expiry"]["booked_at"]
    assert sess_booked < "2026-12-03T15:30"
    o = kill_order("k", "buy", 100) | change
    if "submitted_at" in change:
        o["submitted_at"] = (datetime.fromisoformat(sess_booked) - __import__("datetime").timedelta(
            minutes=1)).isoformat()
    broker["orders"]["k"] = o
    await expiry.book_kill_share_sales(KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_book_share_close_guards(broker, monkeypatch):  # noqa: F811
    sess = await pin_day(broker, monkeypatch)
    fill = {"order_id": "k", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-03T15:30:02Z", "origin": None, "broker_reason": None}
    with pytest.raises(ValueError, match="unknown share-close source"):
        await store.book_share_close(sess["id"], [fill], "by_hand", KILL_AT)
    with pytest.raises(ValueError, match="do not match the delivered lot"):
        await store.book_share_close(sess["id"], [fill | {"quantity": 99}], "kill_switch", KILL_AT)
    with pytest.raises(ValueError, match="do not match"):
        await store.book_share_close(sess["id"], [], "kill_switch", KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"    # rolled back
    row, booked = await store.book_share_close(sess["id"], [fill], "kill_switch", KILL_AT)
    assert booked and row["status"] == "settled"
    again, booked = await store.book_share_close(sess["id"], [fill], "kill_switch", KILL_AT)
    assert not booked and again["realized_pnl"] == row["realized_pnl"]          # compare-and-set


@pytest.mark.asyncio
async def test_book_share_close_refuses_a_closed_lot_or_unbooked_legs(broker, monkeypatch):  # noqa: F811
    from app.db import base
    from app.db.models import TradeRecord
    sess = await pin_day(broker, monkeypatch)
    fill = {"order_id": "k", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-03T15:30:02Z", "origin": None, "broker_reason": None}
    short = (await _trades())[0]
    async with base.session_scope() as db:
        (await db.get(TradeRecord, short.id)).status = "open"
    with pytest.raises(ValueError, match="leg records are not booked"):
        await store.book_share_close(sess["id"], [fill], "kill_switch", KILL_AT)
    async with base.session_scope() as db:
        (await db.get(TradeRecord, short.id)).status = "closed"
        (await db.get(TradeRecord, sess["data"]["expiry"]["stock_trade_id"])).status = "closed"
    with pytest.raises(ValueError, match="lot is missing or no longer open"):
        await store.book_share_close(sess["id"], [fill], "kill_switch", KILL_AT)
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"


@pytest.mark.asyncio
async def test_the_kill_endpoint_survives_any_booking_error(monkeypatch):
    from app.routers import dashboard

    class Report:
        fully_flat = flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {"fully_flat": True}

    async def kill_all(flatten=None):
        return Report()

    async def none(*a, **k):
        return None

    async def held(**k):
        return {}

    async def boom(*a, **k):
        raise RuntimeError("db down")

    async def closed(**k):
        return 0

    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    monkeypatch.setattr(expiry, "book_kill_share_sales", boom)
    assert "trades_closed" in await dashboard.kill_switch()


@pytest.mark.asyncio
async def test_legs_the_kill_closed_just_before_the_close_are_closed(broker, monkeypatch):  # noqa: F811
    """Should-fix 2: a kill at 15:59:58 filled both closes; its ledger close runs at
    16:00:01. The ledger no longer holds the legs, so they close as on main."""
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    assert await close_open_trades(ledger_held=set()) == 2
    assert {t.status for t in await _trades()} == {"closed"}
    assert await close_open_trades(ledger_held={C663}) == 0          # nothing left open


@pytest.mark.asyncio
async def test_kill_keeps_only_the_legs_the_ledger_still_holds(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    assert await close_open_trades(ledger_held={C663, C664}) == 0
    assert {t.status for t in await _trades()} == {"open"}


@pytest.mark.asyncio
async def test_an_untransmitted_leg_past_the_close_is_closed(broker, monkeypatch):  # noqa: F811
    from app.db import base
    from app.db.models import TradeRecord
    _at(monkeypatch, AT_1602)
    async with base.session_scope() as db:
        db.add(TradeRecord(strategy_key=KEY, symbol=C663, side="sell", quantity=1.0,
                           entry_price=1.0, status="open", transmitted=False))
    assert await close_open_trades() == 1


@pytest.mark.asyncio
async def test_a_settled_sessions_lot_record_is_not_kept(broker, monkeypatch):  # noqa: F811
    """held_lots reads shares_open sessions only."""
    from app.db import base
    from app.db.models import QqqSpreadSession, TradeRecord
    sess = await pin_day(broker, monkeypatch)
    async with base.session_scope() as db:
        (await db.get(QqqSpreadSession, sess["id"])).status = "settled"
    await close_open_trades()
    lot = [t for t in await _trades() if t.symbol == "QQQ"][0]
    assert lot.status == "closed"


def _legs(state, short, long):
    state["orders"]["x"] = _mleg("x", short, long, 0.8, 0.4)
    state["positions"] = [{"symbol": short, "qty": "-1", "side": "short", "asset_class": "us_option"},
                          {"symbol": long, "qty": "1", "side": "long", "asset_class": "us_option"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("now, label", [
    (datetime(2026, 12, 2, 21, 0, 0, tzinfo=timezone.utc), "CLASSIFYING"),     # 16:00:00
    (datetime(2026, 12, 2, 21, 3, 59, tzinfo=timezone.utc), "CLASSIFYING"),    # 16:03:59
    (datetime(2026, 12, 2, 21, 4, 0, tzinfo=timezone.utc), "PAST_CLOSE"),      # 16:04:00
    (datetime(2026, 12, 3, 14, 29, 59, tzinfo=timezone.utc), "PAST_CLOSE"),    # 09:29:59 next day
])
async def test_window_boundaries_defer(broker, monkeypatch, now, label):  # noqa: F811
    _at(monkeypatch, now)
    _legs(broker, C663, C664)
    msg = await orders.flatten_all()
    assert getattr(orders, label) in msg and broker["writes"] == []


@pytest.mark.asyncio
async def test_window_ends_at_0930_and_before_the_close_nothing_defers(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc))      # 09:30:00
    _legs(broker, C663, C664)
    with pytest.raises(RuntimeError, match="past the close, not booked"):
        await orders.flatten_all()
    _at(monkeypatch, datetime(2026, 12, 2, 20, 59, 59, tzinfo=timezone.utc))  # 15:59:59
    with pytest.raises(RuntimeError):            # the double refuses the market closes it sends
        await orders.flatten_all()
    assert len(broker["writes"]) == 2


@pytest.mark.asyncio
async def test_half_day_and_holiday_windows(broker, monkeypatch):  # noqa: F811
    s, l = "QQQ261224C00663000", "QQQ261224C00664000"    # 12-24: closes 13:00; 12-25 holiday
    _legs(broker, s, l)
    _at(monkeypatch, datetime(2026, 12, 24, 18, 1, tzinfo=timezone.utc))      # 13:01 ET
    assert orders.PAST_CLOSE in await orders.flatten_all() or orders.CLASSIFYING in await orders.flatten_all()
    _at(monkeypatch, datetime(2026, 12, 26, 15, tzinfo=timezone.utc))         # Sat: still deferred
    assert orders.PAST_CLOSE in await orders.flatten_all()
    _at(monkeypatch, datetime(2026, 12, 28, 14, 31, tzinfo=timezone.utc))     # Mon 09:31: fail closed
    with pytest.raises(RuntimeError, match="past the close, not booked"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_account_holding_less_of_an_expired_leg_fails_closed(broker, monkeypatch):  # noqa: F811
    """M06: in the window, defer only when the account holds the app's whole quantity."""
    _at(monkeypatch, AT_1602)
    broker["orders"]["x"] = _mleg("x", C663, C664, 0.8, 0.4, filled=2)
    broker["positions"] = [{"symbol": C663, "qty": "-1", "side": "short", "asset_class": "us_option"},
                           {"symbol": C664, "qty": "2", "side": "long", "asset_class": "us_option"}]
    with pytest.raises(RuntimeError, match=f"{C663} x2 \\(past the close"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("acct, deferred", [("-1", True), ("-2", True), ("0", False), ("1", False)])
async def test_routing_off_defers_only_what_the_account_holds(broker, monkeypatch, acct, deferred):  # noqa: F811
    """M04/M33/M35: routing off, the same rule as live (account >= app, same side)."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    _at(monkeypatch, datetime(2026, 12, 3, 1, tzinfo=timezone.utc))          # 20:00 ET
    broker["orders"]["x"] = _mleg("x", C663, C664, 0.8, 0.4)
    side = "short" if acct.startswith("-") else "long"
    broker["positions"] = [{"symbol": C663, "qty": acct.lstrip("-"), "side": side,
                            "asset_class": "us_option"},
                           {"symbol": C664, "qty": "1", "side": "long", "asset_class": "us_option"}]
    if deferred:
        msg = await orders.flatten_all()
        assert f"{C663} x-1" in msg or f"{C663} x1" in msg
    else:
        with pytest.raises(RuntimeError, match="not flat"):
            await orders.flatten_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, words", [
    ("accepted", "QQQ close queued until it fills (out of hours: the next open); "
                 "the delivered share lot is still open"),
    ("rejected", "QQQ close order rejected; the delivered share lot is still open"),
])
async def test_out_of_hours_share_close_reports_queued_or_rejected(monkeypatch, status, words):
    """Should-fix 4: the kill report says what happened to the share close."""
    import httpx
    from app.db.base import init_db
    from tests.test_flatten_alpaca import Broker, _filled, _gate_on, _mock, _pos
    from app.broker import alpaca_client as ac_mod
    from app.config import get_settings
    await init_db()
    s = get_settings()
    for k, v in (("apca_api_key_id", "PK"), ("apca_api_secret_key", "sk"),
                 ("apca_api_base_url", "https://paper-api.alpaca.markets")):
        monkeypatch.setattr(s, k, v)
    monkeypatch.setattr(ac_mod, "configured", lambda: True)
    for k in ("_CANCEL_STEP", "_CANCEL_WAIT", "_FLATTEN_STEP", "_FLATTEN_WAIT"):
        monkeypatch.setattr(orders, k, 0.0)
    _gate_on(monkeypatch)

    class Held(Broker):
        def __call__(self, req):
            if req.method == "GET" and req.url.path.startswith("/v2/orders/alp-"):
                self.requests.append(req)
                return httpx.Response(200, json={"id": "alp-1", "status": status})
            return super().__call__(req)

    b = Held(orders=[_filled("e1", "tsys-e1", "QQQ", "buy", 100)], positions=[_pos("QQQ", 100)],
             fill_on_post=False)
    _mock(monkeypatch, b)
    with pytest.raises(RuntimeError) as err:
        await orders.flatten_all()
    assert len(b.posts) == 1 and b.posts[0]["time_in_force"] == "day"
    assert words in str(err.value)


# --- CODE REVIEWER round 2 on 6970c68: Alpaca's 15:45 liquidation, then a kill ------
from tests.test_qqq_expiry import AFTER_DEC1, DEC1, P660, P661  # noqa: E402
from tests.test_qqq_short_only_liquidation import _broker_close, _fill, _sized  # noqa: E402

KILL_1610_DEC1 = datetime(2026, 12, 1, 21, 10, tzinfo=timezone.utc)      # 16:10 ET on 12-01


async def _kill_ledger_close(monkeypatch):
    """The kill handler's ledger close: the held sets it builds, then close_open_trades."""
    from app.routers import dashboard
    ledger_box: dict = {}
    held = await dashboard._index_legs_still_held(check_orders=True, all_held=ledger_box)
    return await close_open_trades(keep_index_symbols=held, ledger_held=ledger_box.get("symbols"))


@pytest.mark.asyncio
async def test_kill_after_close_keeps_short_alpaca_liquidated_leg_for_reconciler(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, KILL_1610_DEC1)
    sess = await _sized(broker, 1)
    broker["orders"]["liq"] = _broker_close("liq", [(P661, "buy", 1, 0.30)])
    assert await _kill_ledger_close(monkeypatch) == 0
    assert [t.status for t in await _trades()] == ["open", "open"]
    _at(monkeypatch, AFTER_DEC1)
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    assert out["status"] == "settled" and out["realized_pnl"] == -5.0     # not -20


@pytest.mark.asyncio
async def test_kill_after_close_both_legs_liquidated_unbooked_kept(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, KILL_1610_DEC1)
    sess = await _sized(broker, 1)
    sess["status"], sess["reason"] = "expiry_pending", "held to expiry"
    await store.save(sess)
    broker["orders"]["liq"] = _broker_close("liq", [(P660, "sell", 1, 0.06), (P661, "buy", 1, 0.14)])
    assert await _kill_ledger_close(monkeypatch) == 0
    _at(monkeypatch, AFTER_DEC1)
    broker["activities"] += [_fill("liq-l", P660, "liq-0", "sell", 1),
                             _fill("liq-s", P661, "liq-1", "buy", 1)]
    out = await expiry.reconcile_qqq_expiry(await store.get_session(KEY, DEC1), now=AFTER_DEC1)
    assert out["status"] == "settled" and out["realized_pnl"] == 17.0


@pytest.mark.asyncio
async def test_the_kills_own_closes_before_the_bell_still_close_the_records(broker, monkeypatch):  # noqa: F811
    """The 15:59:58 case through the handler's held sets: the app's own tagged closes
    filled, so the pre-liquidation ledger holds nothing and the records close."""
    _at(monkeypatch, KILL_1610_DEC1)
    sess = await _sized(broker, 1)
    broker["orders"]["kill"] = _mleg("kill", P661, P660, 0.30, 0.05, opening=False)
    assert await _kill_ledger_close(monkeypatch) == 2
    assert sess["id"]


@pytest.mark.asyncio
async def test_a_lot_booked_after_the_last_kill_gets_no_shortfall_alert(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    old = kill_order("old", "buy", 0, status="canceled")
    old["submitted_at"] = "2026-12-03T14:00:00Z"                   # before this lot's delivery
    broker["orders"]["old"] = old
    await expiry.book_kill_share_sales(KILL_AT)
    assert not any("kill switch" in m for _, m in broker["alerts"])
