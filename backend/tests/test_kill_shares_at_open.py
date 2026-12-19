"""The kill's close of a pin day's delivered QQQ shares (ADR-0022; the PM's 12-18 decision
on CODE REVIEWER's #168 finding): out of hours nothing is queued (a queued DAY order and
Alpaca's own liquidation could both fill at the open); from 09:30:05 the close is sent for
min(app lot, account) after a fresh read; in hours the account is re-read just before
sending; and a still-working kill order is canceled once Alpaca's liquidation shows up."""
from datetime import datetime, timezone

import pytest

from app.broker import alpaca_client as ac
from app.broker import ledger, orders
from app.engine import kill_share_close as ksc
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_kill_hold_to_expiry import KILL_AT, kill_order, pin_day
from tests.test_qqq_awaiting_expiry import _at
from tests.test_qqq_expiry import DEC2, KEY
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

PRE_OPEN = datetime(2026, 12, 3, 13, 30, tzinfo=timezone.utc)      # 08:30 ET on 12-03
OPEN_05 = datetime(2026, 12, 3, 14, 30, 5, tzinfo=timezone.utc)    # 09:30:05 ET
SHORT_LOT = [{"symbol": "QQQ", "qty": "100", "side": "short", "avg_entry_price": "663",
              "asset_class": "us_equity"}]


def accept_writes(monkeypatch, state, order_status="accepted"):
    """The fixture refuses writes; record and accept POST/DELETE of orders here."""
    inner = ac.request

    async def request(method, path, **kw):
        if method == "POST" and path == "/v2/orders":
            state["writes"].append((method, path, kw.get("json")))
            return {"id": f"alp-{len(state['writes'])}", "status": order_status,
                    "client_order_id": kw["json"]["client_order_id"]}
        if method == "DELETE":
            state["writes"].append((method, path, None))
            return None
        if method == "GET" and path.startswith("/v2/orders/alp-"):
            return {"id": path.rsplit("/", 1)[-1], "status": order_status}
        kw.pop("write", None)
        return await inner(method, path, **kw)
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(ledger, "request", request)


async def premarket_kill(state, monkeypatch):
    await pin_day(state, monkeypatch)
    _at(monkeypatch, PRE_OPEN)
    state["positions"] = list(SHORT_LOT)
    accept_writes(monkeypatch, state)
    with pytest.raises(RuntimeError) as err:
        await orders.flatten_all()
    assert state["writes"] == []                                    # nothing queued
    assert f"QQQ x100 ({ksc.DEFERRED})" in str(err.value)
    assert "orders may be queued" not in str(err.value)
    assert (await ksc._state())["status"] == "pending"


@pytest.mark.asyncio
async def test_premarket_kill_then_alpaca_liquidates_at_the_open_sends_nothing(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    broker["positions"] = []                                        # Alpaca liquidated at 09:30
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "skipped"
    assert broker["writes"] == []
    assert sum("no order was sent" in m for _, m in broker["alerts"]) == 1
    assert await ksc.execute_pending(OPEN_05) is None               # once


@pytest.mark.asyncio
async def test_premarket_kill_without_liquidation_closes_at_the_open(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, datetime(2026, 12, 3, 14, 30, 2, tzinfo=timezone.utc))   # 09:30:02
    assert await ksc.execute_pending() is None and broker["writes"] == []    # not before :05
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    (method, path, body), = broker["writes"]
    assert (body["symbol"], body["qty"], body["side"], body["type"], body["time_in_force"]) == (
        "QQQ", "100", "buy", "market", "day")
    assert ac.is_app_owned(body["client_order_id"])
    assert (await ksc._state())["status"] == "sent"
    assert await ksc.execute_pending(OPEN_05) is None               # never twice


@pytest.mark.asyncio
async def test_a_restart_between_the_kill_and_the_open_keeps_the_pending_close(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    monkeypatch.setattr(ksc, "_lock", __import__("asyncio").Lock())   # a new process
    _at(monkeypatch, OPEN_05)
    await expiry.reconcile_pending_qqq_expiries(now=OPEN_05)        # the expiry pass runs it
    assert [w[2]["qty"] for w in broker["writes"]] == ["100"]


@pytest.mark.asyncio
async def test_the_account_holding_less_at_the_open_closes_only_that(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    broker["positions"] = [SHORT_LOT[0] | {"qty": "40"}]            # Alpaca sold 60 already
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "sent"
    assert broker["writes"][0][2]["qty"] == "40"


@pytest.mark.asyncio
async def test_a_retry_after_a_crash_mid_send_reuses_the_client_id(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    await ksc._mark({"status": "sending", "ref": "kept-ref"})
    _at(monkeypatch, OPEN_05)
    seen = []
    real = orders._transmit

    async def transmit(body, ref, what):
        seen.append(ref)
        return await real(body, ref, what)
    monkeypatch.setattr(orders, "_transmit", transmit)
    assert await ksc.execute_pending(OPEN_05) == "sent" and seen == ["kept-ref"]


@pytest.mark.asyncio
async def test_in_hours_the_account_is_re_read_just_before_sending(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)                               # 10:30 ET
    accept_writes(monkeypatch, broker)
    reads = iter([list(SHORT_LOT), []])                              # flat by the second read
    real = ledger.account_positions

    async def positions():
        broker["positions"] = next(reads, [])
        return await real()
    monkeypatch.setattr(ledger, "account_positions", positions)
    with pytest.raises(RuntimeError, match="account position differs: 0"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_in_hours_kill_records_its_share_order_for_the_watchdog(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    broker["positions"] = list(SHORT_LOT)
    accept_writes(monkeypatch, broker)
    with pytest.raises(RuntimeError):                                # still open: queued/working
        await orders.flatten_all()
    state = await ksc._state()
    assert state["status"] == "sent" and state["order_id"] == "alp-1"


def broker_liquidation(side="buy"):
    o = kill_order("liq", side, 100)
    o["client_order_id"] = "liq-uuid"                                # untagged
    o["origin"] = "broker"
    return o


@pytest.mark.asyncio
async def test_b_a_working_kill_order_is_canceled_when_alpaca_liquidates(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    accept_writes(monkeypatch, broker, order_status="accepted")
    await ksc.record_sent("alp-9", "ref-9", KILL_AT.replace(minute=0))
    assert await ksc.cancel_if_alpaca_liquidated() is None           # no broker sale yet
    broker["orders"]["liq"] = broker_liquidation()
    assert await ksc.cancel_if_alpaca_liquidated() == "canceled"
    assert broker["writes"] == [("DELETE", "/v2/orders/alp-9", None)]
    assert sum("canceled the kill switch's" in m for _, m in broker["alerts"]) == 1
    assert await ksc.cancel_if_alpaca_liquidated() is None           # once


@pytest.mark.asyncio
@pytest.mark.parametrize("status, side, origin", [
    ("filled", "buy", "broker"),         # the kill order already filled: nothing to cancel
    ("accepted", "sell", "broker"),      # a broker sale that grows the lot isn't a liquidation
    ("accepted", "buy", "client"),       # a hand sale isn't Alpaca's liquidation
])
async def test_b_leaves_the_order_alone_otherwise(broker, monkeypatch, status, side, origin):  # noqa: F811
    await pin_day(broker, monkeypatch)
    accept_writes(monkeypatch, broker, order_status=status)
    await ksc.record_sent("alp-9", "ref-9", KILL_AT.replace(minute=0))
    broker["orders"]["liq"] = broker_liquidation(side) | {"origin": origin}
    assert await ksc.cancel_if_alpaca_liquidated() is None
    assert broker["writes"] == []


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
    assert ksc.next_open(PRE_OPEN) == datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)
    fri = datetime(2026, 12, 4, 22, tzinfo=timezone.utc)               # Friday 17:00 ET
    assert ksc.next_open(fri) == datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    assert not ksc.market_open(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))   # half day 13:30


@pytest.mark.asyncio
async def test_a_working_alpaca_liquidation_at_the_open_defers_the_send(broker, monkeypatch):  # noqa: F811
    await premarket_kill(broker, monkeypatch)
    liq = broker_liquidation() | {"status": "accepted", "filled_qty": "0"}
    broker["orders"]["liq"] = liq
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) == "waiting_for_alpaca"
    assert broker["writes"] == [] and (await ksc._state())["status"] == "pending"
    broker["orders"]["liq"] |= {"status": "filled", "filled_qty": "100"}     # it filled
    broker["positions"] = []
    assert await ksc.execute_pending(OPEN_05) == "skipped" and broker["writes"] == []


@pytest.mark.asyncio
async def test_a_weekend_kill_closes_at_mondays_open(broker, monkeypatch):  # noqa: F811
    await pin_day(broker, monkeypatch)
    sat = datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
    _at(monkeypatch, sat)
    broker["positions"] = list(SHORT_LOT)
    accept_writes(monkeypatch, broker)
    with pytest.raises(RuntimeError):
        await orders.flatten_all()
    assert broker["writes"] == [] and ksc.next_open(sat) == datetime(2026, 12, 7, 14, 30,
                                                                     tzinfo=timezone.utc)
    mon = datetime(2026, 12, 7, 14, 30, 5, tzinfo=timezone.utc)
    _at(monkeypatch, mon)
    assert await ksc.execute_pending(mon) == "sent"


@pytest.mark.asyncio
async def test_a_lot_booked_before_the_open_sends_nothing(broker, monkeypatch):  # noqa: F811
    """Re-check: the lot is no longer shares_open (e.g. Alpaca's sale was booked)."""
    sess = await premarket_kill(broker, monkeypatch) or await store.get_session(KEY, DEC2)
    fill = {"order_id": "liq", "activity_id": None, "quantity": 100, "price": 665.0,
            "time": "2026-12-03T14:30:01Z", "origin": "broker", "broker_reason": None}
    await store.book_share_close(sess["id"], [fill], "kill_switch", OPEN_05)
    _at(monkeypatch, OPEN_05)
    assert await ksc.execute_pending(OPEN_05) is None and broker["writes"] == []
