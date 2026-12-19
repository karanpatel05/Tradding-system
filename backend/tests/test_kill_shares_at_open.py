"""The kill's close of a pin day's delivered QQQ shares (ADR-0022; the PM's 12-18 decision
on CODE REVIEWER's #168 finding; ARCHITECT's #169 spec): out of hours (and before 09:30:05)
nothing is queued, since a queued DAY order and Alpaca's own liquidation could both fill at
the open; from 09:30:05 the close is sent for min(app lot, account) after a fresh read,
behind the same gates as flatten_all; in hours the account is re-read just before sending;
and a still-working kill order is canceled once Alpaca's liquidation fills after it.

Timeline: the 12-02 pin lot (-100, short) is booked at 10:00 ET on 12-03 (``pin_day``);
the pre-market kill is at 08:30 ET on 12-04, the open's send at 09:30:05 ET on 12-04."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.broker import alpaca_client as ac
from app.broker import ledger, orders
from app.config import get_settings
from app.engine import kill_share_close as ksc
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_kill_hold_to_expiry import kill_order, pin_day, second_pin_day
from tests.test_qqq_awaiting_expiry import _at
from tests.test_qqq_expiry import DEC2, KEY
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

PRE_OPEN = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc)      # 08:30 ET on 12-04
OPEN = datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)          # 09:30:00 ET
OPEN_05 = OPEN + timedelta(seconds=5)
IN_HOURS = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)      # 10:30 ET on 12-04


def short_lot(qty=100, side="short"):
    return [{"symbol": "QQQ", "qty": str(qty), "side": side, "avg_entry_price": "663",
             "asset_class": "us_equity"}]


def accept_writes(monkeypatch, state, *, fill=True, status=None, submitted_at=None,
                  post_error=None):
    """The fixture refuses writes. Accept and record order POST/DELETE here; a POSTed
    order is added to the account's order history (filled, unless ``fill`` is False)."""
    inner = ac.request

    async def request(method, path, **kw):
        if method == "POST" and path == "/v2/orders":
            state["writes"].append((method, path, kw.get("json")))
            if post_error is not None:
                raise post_error
            body, oid = kw["json"], f"alp-{len(state['writes'])}"
            st = status or ("filled" if fill else "accepted")
            state["orders"][oid] = {
                "id": oid, "client_order_id": body["client_order_id"], "symbol": body["symbol"],
                "side": body["side"], "qty": body["qty"], "order_class": "simple",
                "asset_class": "us_equity", "status": st,
                "filled_qty": body["qty"] if st == "filled" else "0",
                "filled_avg_price": "665" if st == "filled" else None,
                "submitted_at": (submitted_at or ksc._now()).astimezone(timezone.utc).isoformat(),
                "filled_at": ksc._now().astimezone(timezone.utc).isoformat() if st == "filled" else None}
            return {"id": oid, "status": st, "client_order_id": body["client_order_id"]}
        if method == "DELETE":
            state["writes"].append((method, path, None))
            return None
        if method == "GET" and path.startswith("/v2/orders/alp-"):
            oid = path.rsplit("/", 1)[-1]
            return state["orders"].get(oid) or {"id": oid, "status": status or "accepted",
                                                "submitted_at": (submitted_at or ksc._now()).isoformat()}
        kw.pop("write", None)
        return await inner(method, path, **kw)
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(ledger, "request", request)


def alerts(state, words):
    return sum(words in m for _, m in state["alerts"])


async def premarket_kill(state, monkeypatch, *, when=PRE_OPEN, **writes):
    sess = await pin_day(state, monkeypatch)
    _at(monkeypatch, when)
    state["positions"] = short_lot()
    accept_writes(monkeypatch, state, **writes)
    msg = await orders.flatten_all()                                  # deferred, not a failure
    assert state["writes"] == []                                      # nothing queued
    assert f"{ksc.PENDING}: QQQ x100" in msg and "orders may be queued" not in msg
    assert (await ksc._state())["status"] == "pending"
    assert alerts(state, "pending until the open") == 1
    return sess


# --- A: the pending close at the open ------------------------------------------------
@pytest.mark.asyncio
async def test_premarket_kill_then_alpaca_liquidates_at_the_open_sends_nothing(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    broker["positions"] = []                                          # Alpaca liquidated at 09:30
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "skipped"
    assert broker["writes"] == []
    assert alerts(broker, "no order was sent") == 1
    assert await ksc.execute_pending(OPEN_05) is None                 # once


@pytest.mark.asyncio
async def test_alpacas_liquidation_is_booked_before_the_close_is_decided(broker, monkeypatch):  # noqa: F811
    """Should-fix 5: the expected path (Alpaca sells it all at 09:30:00) books S1 in the
    pass and sends nothing, without a "book or close by hand" alert."""
    await premarket_kill(broker, monkeypatch)
    liq = kill_order("liq", "buy", 100) | {"client_order_id": "liq-uuid", "origin": "broker",
                                           "submitted_at": "2026-12-04T14:30:00Z",
                                           "filled_at": "2026-12-04T14:30:01Z"}
    broker["orders"]["liq"] = liq
    broker["positions"] = []
    _at(monkeypatch, OPEN_05)
    await expiry.reconcile_pending_qqq_expiries(now=OPEN_05)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"
    assert broker["writes"] == [] and alerts(broker, "no order was sent") == 0


@pytest.mark.asyncio
async def test_premarket_kill_without_liquidation_closes_at_the_open_and_books(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, OPEN + timedelta(seconds=2))
    assert await ksc.execute_pending() is None and broker["writes"] == []      # not before :05
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    (_, _, body), = broker["writes"]
    assert (body["symbol"], body["qty"], body["side"], body["type"], body["time_in_force"]) == (
        "QQQ", "100", "buy", "market", "day")
    assert ac.is_app_owned(body["client_order_id"])
    assert await ksc.execute_pending(OPEN_05) is None                 # never twice
    await expiry.book_kill_share_sales(OPEN_05)                       # the sale books the day
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and "sold by the kill switch" in row["reason"]


@pytest.mark.asyncio
async def test_a_long_lot_is_sold_at_the_open_and_booked(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, PRE_OPEN)
    day3 = await second_pin_day(broker, monkeypatch, long_lot=True)

    async def app_holds(**kw):                 # the lot was built without its option fills
        return {"QQQ": 100}
    monkeypatch.setattr(ledger, "app_net_positions", app_holds)
    broker["positions"] = short_lot(side="long")
    accept_writes(monkeypatch, broker)
    msg = await orders.flatten_all()
    assert broker["writes"] == [] and ksc.PENDING in msg
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    assert broker["writes"][0][2]["side"] == "sell"
    await expiry.book_kill_share_sales(OPEN_05)
    assert (await store.get_session(KEY, day3))["status"] == "settled"


@pytest.mark.asyncio
async def test_a_restart_before_the_open_keeps_and_rearms_the_pending_close(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    monkeypatch.setattr(ksc, "_lock", asyncio.Lock())                 # a new process
    armed = []
    monkeypatch.setattr(ksc, "schedule_at_open", lambda: armed.append(1))
    await ksc.rearm()                                                 # startup re-arms the one-shot
    assert armed == [1]
    _at(monkeypatch, OPEN_05)
    await expiry.reconcile_pending_qqq_expiries(now=OPEN_05)          # and the expiry pass sends
    assert [w[2]["qty"] for w in broker["writes"]] == ["100"]


@pytest.mark.asyncio
async def test_startup_does_not_arm_without_a_pending_close(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    armed = []
    monkeypatch.setattr(ksc, "schedule_at_open", lambda: armed.append(1))
    await ksc.rearm()
    assert armed == []


@pytest.mark.asyncio
async def test_the_one_shot_waits_for_the_open_plus_five_seconds(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    slept, passes = [], []

    async def fake_sleep(s):
        slept.append(s)

    async def fake_pass(now=None, *, book_first=False):
        passes.append(book_first)
    monkeypatch.setattr(ksc.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(ksc, "run_pass", fake_pass)
    await ksc._at_open()
    assert slept == [3605.0] and passes == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("when", [
    datetime(2026, 12, 4, 21, 1, tzinfo=timezone.utc),               # 16:01 ET: after the close
    datetime(2026, 12, 5, 15, tzinfo=timezone.utc),                  # Saturday: no session
])
async def test_never_sent_outside_the_session(broker, monkeypatch, when):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, when)
    assert await ksc.execute_pending(when) is None and broker["writes"] == []


@pytest.mark.asyncio
async def test_the_account_on_the_other_side_sends_nothing(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    broker["positions"] = short_lot(side="long")
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "skipped" and broker["writes"] == []


@pytest.mark.asyncio
async def test_the_account_holding_less_at_the_open_closes_only_that(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    broker["positions"] = short_lot(40)                               # Alpaca sold 60 already
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    assert broker["writes"][0][2]["qty"] == "40"


@pytest.mark.asyncio
async def test_nothing_is_sent_when_the_app_no_longer_holds_shares(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, OPEN_05)

    async def no_app_shares(**kw):
        return {}
    monkeypatch.setattr(ledger, "app_net_positions", no_app_shares)
    assert await ksc.execute_pending(OPEN_05) == "nothing_held" and broker["writes"] == []


@pytest.mark.asyncio
async def test_live_orders_off_blocks_the_send_and_keeps_it_pending(broker, monkeypatch):  # noqa: F811
    """Blocker 1: the same gates as flatten_all."""
    await premarket_kill(broker, monkeypatch)
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "blocked"
    assert await ksc.execute_pending(OPEN_05) == "blocked"
    assert broker["writes"] == [] and (await ksc._state())["status"] == "pending"
    assert alerts(broker, "live orders are off") == 1
    monkeypatch.setattr(get_settings(), "enable_live_orders", True)
    monkeypatch.setattr(ac, "configured", lambda: False)
    assert await ksc.execute_pending(OPEN_05) == "blocked" and broker["writes"] == []


@pytest.mark.asyncio
async def test_the_ref_is_persisted_before_the_send_and_reused(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, OPEN_05)
    seen = []

    async def crash(body, ref, what):
        seen.append(ref)
        state = await ksc._state()
        assert (state["status"], state["ref"]) == ("sending", ref)    # saved before the POST
        raise RuntimeError("process died")
    monkeypatch.setattr(orders, "_transmit", crash)
    assert await ksc.execute_pending(OPEN_05) == "failed"
    real = []

    async def transmit(body, ref, what):
        real.append(ref)
        return {"transmitted": True, "order_id": "alp-1", "ref": ref}
    monkeypatch.setattr(orders, "_transmit", transmit)
    assert await ksc.execute_pending(OPEN_05) == "sent" and real == seen


@pytest.mark.asyncio
@pytest.mark.parametrize("out, result, status", [
    ({"transmitted": False, "unknown_state": True, "detail": "5xx"}, "retry", "sending"),
    ({"transmitted": False, "http_status": 429, "detail": "rate"}, "retry", "sending"),
    ({"transmitted": False, "http_status": 422, "detail": "rejected by Alpaca: no"}, "failed", "failed"),
])
async def test_send_outcomes(broker, monkeypatch, out, result, status):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, OPEN_05)

    async def transmit(body, ref, what):
        return {**out, "ref": ref}
    monkeypatch.setattr(orders, "_transmit", transmit)
    assert await ksc.execute_pending(OPEN_05) == result
    assert (await ksc._state())["status"] == status
    assert alerts(broker, "was not sent") == (1 if result == "failed" else 0)


@pytest.mark.asyncio
async def test_a_second_kill_never_overwrites_a_close_being_sent(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    await ksc._mark({"status": "sending", "ref": "kept"})
    assert await ksc.record_pending(PRE_OPEN) is False
    assert (await ksc._state())["ref"] == "kept"


@pytest.mark.asyncio
async def test_a_working_alpaca_liquidation_at_the_open_waits_then_alerts(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    liq = kill_order("liq", "buy", 0, status="accepted") | {
        "client_order_id": "liq-uuid", "origin": "broker", "submitted_at": "2026-12-04T14:30:00Z"}
    broker["orders"]["liq"] = liq
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "waiting_for_alpaca"
    later = OPEN_05 + ksc.WAIT_ALERT_AFTER
    _at(monkeypatch, later)
    assert await ksc.execute_pending(later) == "waiting_for_alpaca"
    assert alerts(broker, "still waiting") == 1 and broker["writes"] == []
    broker["orders"]["liq"] |= {"status": "filled", "filled_qty": "100"}
    broker["positions"] = []
    assert await ksc.execute_pending(later) == "skipped" and broker["writes"] == []


@pytest.mark.asyncio
async def test_a_weekend_kill_closes_at_mondays_open(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch, when=datetime(2026, 12, 5, 15, tzinfo=timezone.utc))
    assert ksc.next_open(datetime(2026, 12, 5, 15, tzinfo=timezone.utc)) == datetime(
        2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    mon = datetime(2026, 12, 7, 14, 30, 5, tzinfo=timezone.utc)
    _at(monkeypatch, mon)
    assert await ksc.execute_pending(mon) == "sent"


@pytest.mark.asyncio
async def test_a_lot_booked_before_the_open_sends_nothing(broker, monkeypatch):  # noqa: F811
    sess = await premarket_kill(broker, monkeypatch)
    fill = {"order_id": "liq", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-04T14:30:01Z", "origin": "broker", "broker_reason": None}
    await store.book_share_close(sess["id"], [fill], "alpaca_liquidation", OPEN_05)
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) is None and broker["writes"] == []


# --- kills in hours --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_kill_in_the_first_five_seconds_waits_for_the_open_path(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch, when=OPEN + timedelta(seconds=2))


@pytest.mark.asyncio
async def test_an_in_hours_kill_never_sends_beside_a_pending_close(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, IN_HOURS)
    msg = await orders.flatten_all()
    assert broker["writes"] == [] and ksc.PENDING in msg               # the open path sends it


@pytest.mark.asyncio
async def test_in_hours_the_account_is_re_read_just_before_sending(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, IN_HOURS)
    accept_writes(monkeypatch, broker)
    reads = iter([short_lot(), []])                                    # flat by the second read
    real = ledger.account_positions

    async def positions():
        broker["positions"] = next(reads, [])
        return await real()
    monkeypatch.setattr(ledger, "account_positions", positions)
    with pytest.raises(RuntimeError, match="account position differs: 0"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_in_hours_the_send_is_capped_at_the_account(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, IN_HOURS)
    accept_writes(monkeypatch, broker, fill=False)
    reads = iter([short_lot(), short_lot(40)])
    real = ledger.account_positions

    async def positions():
        broker["positions"] = next(reads, short_lot(40))
        return await real()
    monkeypatch.setattr(ledger, "account_positions", positions)
    with pytest.raises(RuntimeError):
        await orders.flatten_all()
    assert broker["writes"][0][2]["qty"] == "40"
    state = await ksc._state()
    assert state["status"] == "sent" and state["order_id"] == "alp-1"


@pytest.mark.asyncio
async def test_a_db_error_on_the_delivered_lot_never_stops_the_other_positions(broker, monkeypatch):  # noqa: F811
    """Blocker 2: the emergency button still attempts every other position."""
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, IN_HOURS)
    broker["orders"]["aapl"] = {**kill_order("aapl", "buy", 10), "symbol": "AAPL"}
    broker["positions"] = short_lot() + [{"symbol": "AAPL", "qty": "10", "side": "long",
                                          "asset_class": "us_equity", "avg_entry_price": "1"}]
    accept_writes(monkeypatch, broker)

    async def locked():
        raise RuntimeError("database is locked")
    monkeypatch.setattr(ksc, "has_delivered_lot", locked)
    with pytest.raises(RuntimeError, match="delivered-lot check failed"):
        await orders.flatten_all()
    assert [w[2]["symbol"] for w in broker["writes"]] == ["AAPL"]


@pytest.mark.asyncio
async def test_a_db_error_recording_the_pending_close_sends_nothing_and_continues(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    _at(monkeypatch, PRE_OPEN)
    broker["positions"] = short_lot()
    accept_writes(monkeypatch, broker)

    async def locked(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(ksc, "record_pending", locked)
    with pytest.raises(RuntimeError, match="pending close not recorded"):
        await orders.flatten_all()
    assert broker["writes"] == []


# --- B: the watchdog -------------------------------------------------------------------
def broker_sale(qty=100, side="buy", submitted="2026-12-04T15:40:00Z", status="filled"):
    o = kill_order("liq", side, qty, status=status)
    return o | {"client_order_id": "liq-uuid", "origin": "broker", "submitted_at": submitted}


async def kill_order_working(state, monkeypatch):
    await pin_day(state, monkeypatch)
    _at(monkeypatch, IN_HOURS)
    accept_writes(monkeypatch, state, fill=False, submitted_at=IN_HOURS)
    await ksc.record_sent("alp-9", "ref-9", IN_HOURS)


@pytest.mark.asyncio
async def test_b_a_working_kill_order_is_canceled_when_alpaca_fills_after_it(broker, monkeypatch):  # noqa: F811
    await kill_order_working(broker, monkeypatch)
    assert await ksc.cancel_if_alpaca_liquidated() is None             # no broker sale yet
    broker["orders"]["liq"] = broker_sale()
    await ksc.run_pass(IN_HOURS)                                       # wired into the pass
    assert broker["writes"] == [("DELETE", "/v2/orders/alp-9", None)]
    assert alerts(broker, "canceled the kill switch's") == 1
    assert await ksc.cancel_if_alpaca_liquidated() is None             # once


@pytest.mark.asyncio
@pytest.mark.parametrize("sale", [
    broker_sale(60, submitted="2026-12-04T14:30:00Z"),                 # before the kill order
    broker_sale(0, status="canceled"),                                 # never filled
    broker_sale(side="sell"),                                          # grows the lot
    broker_sale() | {"origin": "client"},                              # a hand sale
])
async def test_b_leaves_the_kill_order_alone_otherwise(broker, monkeypatch, sale):  # noqa: F811
    await kill_order_working(broker, monkeypatch)
    broker["orders"]["liq"] = sale
    assert await ksc.cancel_if_alpaca_liquidated() is None
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_b_ignores_a_kill_order_that_already_filled(broker, monkeypatch):  # noqa: F811
    await kill_order_working(broker, monkeypatch)
    accept_writes(monkeypatch, broker, status="filled", submitted_at=IN_HOURS)
    broker["orders"]["liq"] = broker_sale()
    assert await ksc.cancel_if_alpaca_liquidated() is None and broker["writes"] == []


# --- the kill endpoint and the clock ------------------------------------------------------
@pytest.mark.asyncio
async def test_the_kill_endpoint_schedules_the_open_close_only_when_pending(broker, monkeypatch):  # noqa: F811
    from app.routers import dashboard

    class Report:
        fully_flat = flatten_ok = False
        flatten_error = "x"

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
    scheduled = []
    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    monkeypatch.setattr(expiry, "book_kill_share_sales", none)
    monkeypatch.setattr(ksc, "schedule_at_open", lambda: scheduled.append(1))
    await pin_day(broker, monkeypatch)
    await dashboard.kill_switch()
    assert scheduled == []
    await ksc.record_pending(PRE_OPEN)
    await dashboard.kill_switch()
    assert scheduled == [1]


def test_market_clock():
    assert not ksc.market_open(PRE_OPEN) and ksc.market_open(OPEN_05)
    assert not ksc.can_send_now(OPEN + timedelta(seconds=4)) and ksc.can_send_now(OPEN_05)
    assert ksc.next_open(PRE_OPEN) == OPEN
    fri = datetime(2026, 12, 4, 22, tzinfo=timezone.utc)               # Friday 17:00 ET
    assert ksc.next_open(fri) == datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    assert not ksc.market_open(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))   # half day 13:30
    assert ksc.next_open(datetime(2026, 12, 24, 19, tzinfo=timezone.utc)) == datetime(
        2026, 12, 28, 14, 30, tzinfo=timezone.utc)                    # Christmas rolls forward
