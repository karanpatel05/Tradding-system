"""A QQQ spread held through expiry: Alpaca paper removes the exercised/assigned legs from
the account hours before it posts the OPASN/OPEXC/OPEXP activities the expiry reconciler
books from (12-14: positions [] at 22:52 ET, activities not yet posted). The app ledger
rightly still holds the legs, so a restart raised a false reconciliation_failed and the
kill switch reported "Flatten incomplete". Until 09:30 ET on the next session day, a leg
of a session awaiting expiry evidence that the account shows FLAT in exactly the app's
quantity is "awaiting broker expiry booking" (info): no alert, no drift warning, never
ordered. Anything else still fails closed, and nothing is retired without evidence."""
import asyncio
from datetime import datetime, timezone

import pytest

from app.broker import account, ledger, orders
from app.engine import recovery
from app.engine.reconciliation import fetch_snapshot, reconcile
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_expiry import C663, C664, KEY, _pin_ledger_clock, dec2
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

NIGHT = datetime(2026, 12, 3, 4, tzinfo=timezone.utc)          # 23:00 ET on 12-02
BEFORE_OPEN = datetime(2026, 12, 3, 14, 29, tzinfo=timezone.utc)  # 09:29 ET on 12-03
PAST_0930 = datetime(2026, 12, 3, 14, 31, tzinfo=timezone.utc)   # 09:31 ET on 12-03
LINES = [f"{C663}: account 0, app-owned -1 (awaiting broker expiry booking)",
         f"{C664}: account 0, app-owned 1 (awaiting broker expiry booking)"]


def _at(monkeypatch, now):
    _pin_ledger_clock(monkeypatch, now)
    monkeypatch.setattr(expiry, "_now", lambda: now)


async def _issues():
    snap = await fetch_snapshot()
    local = await recovery.local_open_positions()
    return snap["issues"] + reconcile(snap["positions"], local).discrepancies, snap["awaiting"]


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [NIGHT, BEFORE_OPEN])
async def test_flat_at_the_broker_before_the_activities_post_is_awaiting_not_a_mismatch(
        broker, monkeypatch, now):  # noqa: F811
    _at(monkeypatch, now)
    await dec2(broker)                       # "error", still open after the close
    broker["positions"] = []                 # Alpaca already flat; no activities yet
    assert await ledger.app_net_positions() == {C663: -1, C664: 1}   # ledger unchanged
    assert await expiry.awaiting_booking() == {C663: -1, C664: 1}
    issues, awaiting = await _issues()
    assert issues == [] and awaiting == LINES


@pytest.mark.asyncio
async def test_an_expiry_pending_day_is_awaiting_too(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, NIGHT)
    sess = await dec2(broker)
    sess["status"], sess["reason"] = "expiry_pending", "held to expiry at max loss"
    await store.save(sess)
    broker["positions"] = []
    assert (await _issues()) == ([], LINES)


@pytest.mark.asyncio
async def test_an_error_day_with_another_reason_is_still_a_mismatch(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, NIGHT)
    sess = await dec2(broker)
    sess["reason"] = "close rejected"
    await store.save(sess)
    broker["positions"] = []
    issues, awaiting = await _issues()
    assert len(issues) == 2 and awaiting == []


@pytest.mark.asyncio
async def test_an_account_that_is_not_flat_is_still_a_mismatch(broker, monkeypatch):  # noqa: F811
    """The account holds the contract the other way: not the expected gap."""
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    broker["positions"] = [{"symbol": C663, "qty": "1", "side": "long",
                            "avg_entry_price": "0.8", "asset_class": "us_option"}]
    issues, awaiting = await _issues()
    assert issues == [f"{C663}: account 1 < app-owned -1"]
    assert awaiting == [LINES[1]]            # only the flat leg is deferred


@pytest.mark.asyncio
async def test_no_activities_by_0930_the_next_session_day_is_a_mismatch_again(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, PAST_0930)
    await dec2(broker)
    broker["positions"] = []
    assert await expiry.awaiting_booking() == {}
    issues, awaiting = await _issues()
    assert issues == [f"{C663}: account 0 < app-owned -1", f"{C664}: account 0 < app-owned 1"]
    assert awaiting == []


@pytest.mark.asyncio
async def test_recovery_logs_awaiting_and_raises_no_alert(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, NIGHT)
    sess = await dec2(broker)
    broker["positions"] = []
    logged = []

    async def log_event(msg, **kw):
        logged.append((msg, kw.get("level", "info")))

    async def no_reconcile(**kw):            # the expiry pass: evidence still pending
        return None
    monkeypatch.setattr(recovery, "log_event", log_event)
    monkeypatch.setattr("app.strategies.qqq_credit_spread.expiry.reconcile_pending_qqq_expiries",
                        no_reconcile)
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    assert await recovery.run_recovery() is True
    assert broker["alerts"] == []
    assert [m for m, _ in logged] == [f"Recovery: {line}" for line in LINES] + [
        "Recovery clean — READY"]
    assert all(level == "info" for _, level in logged)
    # Evidence-only: the legs stay open in the app until the activities are booked.
    legs = await store.leg_records(sess["data"]["trade_ids"])
    assert {leg["status"] for leg in legs.values()} == {"open"}
    assert (await store.get_session(KEY, sess["session_date"]))["status"] == "error"


@pytest.mark.asyncio
async def test_the_kill_switch_reports_awaiting_and_sends_nothing(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    broker["positions"] = []
    out = await orders.flatten_all()
    assert out == (f"awaiting broker expiry booking: {C663} x1, {C664} x1 (flat at Alpaca, "
                   "nothing sent); No open positions.")
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_kill_switch_fails_closed_after_0930(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, PAST_0930)
    await dec2(broker)
    broker["positions"] = []
    with pytest.raises(RuntimeError, match="Flatten incomplete") as err:
        await orders.flatten_all()
    assert "account position differs: 0" in str(err.value)
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_positions_view_omits_awaiting_legs_without_a_drift_warning(
        broker, monkeypatch, caplog):  # noqa: F811
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    broker["positions"] = []
    fake = account.ac.request

    async def request(method, path, **kw):
        return {"account_number": "PA0000"} if path == "/v2/account" else await fake(method, path, **kw)
    monkeypatch.setattr(account.ac, "request", request)
    with caplog.at_level("INFO", logger="trading"):
        assert await account.positions() == account.PositionsRead([], None)
    assert not any("drift" in r.getMessage() for r in caplog.records)
    assert sum("awaiting broker expiry booking" in r.getMessage() for r in caplog.records) == 2


@pytest.mark.asyncio
async def test_a_ledger_quantity_other_than_the_sessions_legs_is_still_a_mismatch(
        broker, monkeypatch):  # noqa: F811
    """Another app fill on the same contracts (-2/+2 in the ledger vs the session's
    -1/+1 legs): not the expected expiry gap, so it fails closed everywhere."""
    from tests.test_qqq_expiry import DEC2, _fill, _mleg
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    broker["orders"]["extra"] = _mleg("extra", C663, C664, 0.80, 0.40)
    broker["activities"] += [_fill("fill-x-s", C663, "extra-s", "sell_short", DEC2),
                             _fill("fill-x-l", C664, "extra-l", "buy", DEC2)]
    broker["positions"] = []
    assert await ledger.app_net_positions() == {C663: -2, C664: 2}
    issues, awaiting = await _issues()
    assert f"{C663}: account 0 < app-owned -2" in issues and awaiting == []
    with pytest.raises(RuntimeError, match="account position differs: 0"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_routing_off_kill_switch_reports_awaiting_too(broker, monkeypatch):  # noqa: F811
    """BACKEND's nit: with ENABLE_LIVE_ORDERS off the kill switch only reports. Awaiting
    legs are not "not flat" there either; past 09:30 they are again."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    broker["positions"] = []
    assert await orders.flatten_all() == (
        f"awaiting broker expiry booking: {C663} x1, {C664} x1 (flat at Alpaca, nothing "
        "sent); No open positions.")
    _at(monkeypatch, PAST_0930)
    with pytest.raises(RuntimeError, match="not flat"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_kill_switch_closes_a_real_position_and_still_reports_awaiting(
        broker, monkeypatch):  # noqa: F811
    """CODE REVIEWER N1: an awaiting QQQ leg next to a real app position the account
    holds. The kill switch closes the real one; the settle poll still reads the awaiting
    legs from the ledger, which must not turn into a "still open" failure."""
    from app.broker import alpaca_client as ac
    _at(monkeypatch, NIGHT)
    await dec2(broker)
    stock = {"id": "stk-open", "client_order_id": ac.tag("manual-QQQ-stk-open"),
             "symbol": "QQQ", "side": "buy", "qty": "10", "filled_qty": "10",
             "filled_avg_price": "630", "status": "filled", "order_class": "simple",
             "asset_class": "us_equity"}
    broker["orders"]["stk-open"] = stock
    broker["positions"] = [{"symbol": "QQQ", "qty": "10", "side": "long",
                            "avg_entry_price": "630", "asset_class": "us_equity"}]
    assert await ledger.app_net_positions() == {C663: -1, C664: 1, "QQQ": 10}
    fake = ac.request
    sent = []

    async def request(method, path, *, params=None, json=None, **kw):
        if method == "POST" and path == "/v2/orders":     # fills at once, account flat
            sent.append(json)
            order = {**stock, "id": "stk-close", "client_order_id": json["client_order_id"],
                     "side": json["side"], "qty": json["qty"], "filled_qty": json["qty"]}
            broker["orders"]["stk-close"] = order
            broker["positions"] = []
            return order
        return await fake(method, path, params=params, json=json, **kw)
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(ledger, "request", request)
    # A real settle wait: the poll must not keep waiting on the awaiting legs.
    monkeypatch.setattr(orders, "_FLATTEN_WAIT", 30)
    monkeypatch.setattr(orders, "_FLATTEN_STEP", 0.01)
    out = await asyncio.wait_for(orders.flatten_all(), timeout=5)
    assert [(o["symbol"], o["side"], o["qty"]) for o in sent] == [("QQQ", "sell", "10")]
    assert out == (f"awaiting broker expiry booking: {C663} x1, {C664} x1 (flat at Alpaca, "
                   "nothing sent); Flattened 1 position(s): QQQ x10")
