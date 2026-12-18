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
    assert await close_open_trades() == 2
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
    assert len(kills) == 1 and "sold 30 of 100 delivered QQQ shares; 70 still open" in kills[0]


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
