"""The ETF fly must close through confirmed orders, including on a shortened session."""
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.db.base import init_db, session_scope
from app.db.models import SystemFlag, TradeRecord, XspFlySession
from app.strategies.xsp_iron_fly import calendar, expiry_evidence, spy_settlement, store
from app.strategies.xsp_iron_fly.alpaca_executor import AlpacaFlyExecutor, option_tick
from app.strategies.xsp_iron_fly.feed import Contract, Quote, Spot
from app.strategies.xsp_iron_fly.params import IronFlyParams
from app.strategies.xsp_iron_fly.runner import IronFlyRunner
from tests.test_xsp_fly_sim import FakeFeed, SimClock, at, flat
from tests.xsp_fakes import FakeAlpaca, TestExec


KEY = "spy_iron_fly"
MONDAY = date(2026, 11, 23)
EARLY_CLOSE = date(2026, 11, 27)


class EtfFeed:
    def __init__(self, clock):
        self.clock = clock
        self.no_bid = None

    def spot(self, _):
        return Spot(600.1, self.clock.now())

    def data_ready(self):
        return True

    async def subscribe(self, _):
        pass

    async def contracts(self, ticker, d):
        chain = []
        for right, strike in (("P", 590), ("P", 600), ("C", 600), ("C", 610)):
            sym = f"{ticker}{d:%y%m%d}{right}{strike * 1000:08d}"
            chain.append(Contract(right, strike, sym, sym, calendar.close_time(d)))
        return chain

    def quote(self, symbol):
        if self.no_bid == symbol and self.clock.now().hour >= 15:
            return Quote(0, 0.05, self.clock.now())
        bid = 3.05 if symbol.endswith("00600000") else 0.45
        return Quote(bid, bid + 0.04, self.clock.now())

    async def settlement_price(self, *args):
        raise AssertionError("SPY must never request an index cash settlement")


class EtfBroker(FakeAlpaca):
    blocked_short = None

    def _touch(self, sym):
        q = self.feed.quote(sym)
        return q.bid, q.ask

    async def submit(self, body, intent, qty):
        if body.get("symbol") == self.blocked_short and body.get("position_intent") == "buy_to_close":
            self.bodies.append(body)
            return {"transmitted": False, "detail": "close rejected by test broker"}
        return await super().submit(body, intent, qty)


@pytest_asyncio.fixture(autouse=True)
async def clean_db():
    await init_db()
    async with session_scope() as db:
        await db.execute(delete(XspFlySession))
        await db.execute(delete(TradeRecord).where(TradeRecord.strategy_key.in_((KEY, "xsp_iron_fly"))))
        await db.execute(delete(SystemFlag).where(SystemFlag.key.in_(
            ("spy_fly_halt", store.HALT_FLAG))))


def setup_day(d=MONDAY, *, pre_close=True, **changes):
    clock = SimClock(at(d, 9, 45))
    feed = EtfFeed(clock)
    broker = EtfBroker(feed)
    ex = AlpacaFlyExecutor(broker, feed, clock, window=2, step=0.5)
    params = replace(IronFlyParams(), ticker="SPY", close_before_settlement=pre_close,
                     flatten_minutes_before_close=30, monitor_interval=60, close_retry_seconds=60, **changes)

    async def equity():
        return 5000

    runner = IronFlyRunner(KEY, params, feed, ex, clock, equity_fn=equity)
    return runner, broker, feed, clock


@pytest.mark.asyncio
@pytest.mark.parametrize("d", [MONDAY, EARLY_CLOSE])
async def test_close_uses_broker_fills_before_regular_or_early_close(d):
    # Override the half-day entry guard to exercise close scheduling for a held fly.
    runner, broker, _, _ = setup_day(d, min_minutes_to_close=120)
    s = await runner.run_session(d)
    assert s["status"] == "closed" and s["settlement_price"] is None
    exits = [f for f in s["fills"] if f["kind"] == "pre_settlement"]
    assert len(exits) == 4 and all(f["order_id"] for f in exits)
    close_time = calendar.close_time(d)
    assert close_time - timedelta(minutes=30) <= datetime.fromisoformat(exits[0]["ts"]) < close_time
    assert [f["side"] for f in exits] == ["BUY", "BUY", "SELL", "SELL"]
    assert s["fees"] == 8 and s["reconciliation"]["ok"]
    assert s["realized_pnl"] == pytest.approx(-24.0)
    assert await broker.positions() == {}
    assert option_tick(3.07, "SPY") == 0.01
    first_close = next(b for b in broker.bodies if b.get("position_intent") == "buy_to_close")
    assert first_close["limit_price"] == "3.14"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["short_rejected", "wing_no_bid", "close_unknown", "broker_mismatch"])
async def test_failed_close_keeps_record_open_for_assignment_review(failure):
    runner, broker, feed, clock = setup_day()
    short = "SPY261123C00600000"
    wing = "SPY261123C00610000"
    if failure == "short_rejected":
        broker.blocked_short = short
    elif failure == "wing_no_bid":
        feed.no_bid = wing
    elif failure == "close_unknown":
        broker.unreadable_intents.add("buy_to_close")
    else:
        broker.extra[wing] = 1
    s = await runner.run_session(MONDAY)
    assert s["status"] == "error" and s["realized_pnl"] is None and s["settlement_price"] is None
    assert await store.halt_reason(key=KEY) and await store.halt_reason() is None
    assert all(f["kind"] not in ("abandon", "settle") for f in s["fills"])
    if failure in ("short_rejected", "close_unknown"):
        assert not any(b.get("symbol") == wing and b.get("side") == "sell" for b in broker.bodies)
    day2 = MONDAY + timedelta(days=1)
    clock.t = at(day2, 9, 45)
    orders_before = len(broker.bodies)
    await runner.recover_stale(day2)
    await store.clear_halt(key=KEY)
    skipped = await runner.run_session(day2)
    assert skipped["status"] == "skipped" and skipped["ticker"] == "SPY"
    assert "reconciliation" in skipped["reason"] and len(broker.bodies) == orders_before


@pytest.mark.asyncio
async def test_unknown_spy_order_halts_spy_while_xsp_can_enter_and_settle():
    spy, broker, _, _ = setup_day()
    broker.unknown, broker.lookup = True, "error"
    affected = await spy.run_session(MONDAY)
    assert affected["status"] == "error" and await store.halt_reason(key=KEY) == affected["reason"]
    assert len(broker.bodies) == 1

    clock = SimClock(at(MONDAY, 9, 45))
    feed = FakeFeed(clock, flat())
    executor = TestExec(feed, clock, port=FakeAlpaca(feed))
    xsp = IronFlyRunner("xsp_iron_fly", replace(IronFlyParams(), monitor_interval=60), feed,
                        executor, clock, equity_fn=spy.equity_fn)
    unaffected = await xsp.run_session(MONDAY)
    assert unaffected["status"] == "settled"
    assert len([fill for fill in unaffected["fills"] if fill["kind"] == "entry"]) == 4
    assert await store.halt_reason(key=KEY) == affected["reason"]


@pytest.mark.asyncio
async def test_legacy_exit_only_worker_never_opens_a_new_session():
    runner, _, _, _ = setup_day()
    legacy = IronFlyRunner("xsp_iron_fly", IronFlyParams(), runner.feed, runner.ex, runner.clock,
                           equity_fn=runner.equity_fn)
    await legacy.run_forever(manage_only=True)
    assert await store.get_session("xsp_iron_fly", MONDAY) is None


@pytest.mark.asyncio
async def test_legacy_exit_only_worker_finishes_existing_fly_and_returns():
    runner, _, _, clock = setup_day()
    feed = FakeFeed(clock, flat())
    executor = TestExec(feed, clock, port=FakeAlpaca(feed))
    legacy = IronFlyRunner("xsp_iron_fly", replace(IronFlyParams(), monitor_interval=60), feed,
                           executor, clock, equity_fn=runner.equity_fn)
    assert (await legacy._enter(MONDAY, calendar.close_time(MONDAY)))["status"] == "open"
    clock.t = at(MONDAY, 15, 58)
    await legacy.run_forever(manage_only=True)
    assert not await store.has_unfinished("xsp_iron_fly")
    assert (await store.get_session("xsp_iron_fly", MONDAY))["status"] == "settled"
    assert await store.get_session("xsp_iron_fly", MONDAY + timedelta(days=1)) is None


@pytest.mark.asyncio
async def test_restart_after_etf_expiry_preserves_assignable_exposure():
    runner, broker, _, clock = setup_day()
    assert (await runner._enter(MONDAY, calendar.close_time(MONDAY)))["status"] == "open"
    before = len(broker.bodies)
    clock.t = at(MONDAY, 16, 5)
    session = await runner.run_session(MONDAY)
    assert session["status"] == "error" and session["realized_pnl"] is None
    assert len(broker.bodies) == before and len(await broker.positions()) == 4


@pytest.mark.asyncio
async def test_pause_during_monitoring_finishes_closes_and_prevents_next_entry():
    runner, broker, _, clock = setup_day()
    checks = []

    async def paused():
        checks.append(clock.now())
        return clock.now() >= at(MONDAY, 10)

    runner.entries_paused_fn = paused
    await runner.run_forever()
    assert (await store.get_session(KEY, MONDAY))["status"] == "closed"
    assert await broker.positions() == {} and clock.now().date() == MONDAY
    assert checks[0] == at(MONDAY, 9, 45) and checks[-1] >= at(MONDAY, 10)


@pytest.mark.asyncio
async def test_pause_racing_an_entry_plan_prevents_first_order():
    runner, broker, _, _ = setup_day()

    async def paused():
        return await store.get_session(KEY, MONDAY) is not None

    runner.entries_paused_fn = paused
    await runner.run_forever()
    assert (await store.get_session(KEY, MONDAY))["status"] == "skipped"
    assert not broker.bodies


def test_live_spy_stop_is_independent_of_archived_settings(monkeypatch):
    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "xsp_fly_stop_mult", 2.25)
    monkeypatch.setattr(settings, "xsp_fly_stop_trigger", "mark")
    live = IronFlyParams.for_spy(settings)
    assert (live.stop_mult, live.stop_trigger) == (1.5, "ask")
    for legacy in (IronFlyParams.from_settings(settings), IronFlyParams.for_spy(settings, pre_expiry_close=True)):
        assert (legacy.stop_mult, legacy.stop_trigger) == (2.25, "mark")


@pytest.mark.asyncio
async def test_pause_during_reprice_keeps_filled_fly_and_cancels_remaining_entry(monkeypatch):
    runner, broker, feed, clock = setup_day(pre_close=False)
    broker.fill_cap, broker.fill_once = 1, True
    async def two_flies():
        return 10000
    async def paused():
        return bool(broker.bodies)
    def tight_quote(sym):
        price = 3 if sym.endswith("00600000") else .50
        return Quote(price, price, clock.now())
    async def pending(_):
        return {"status": "pending", "issues": []}
    runner.equity_fn, runner.entries_paused_fn = two_flies, paused
    monkeypatch.setattr(feed, "quote", tight_quote)
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", pending)
    session = await runner.run_session(MONDAY)
    assert session["contracts"] == 1 and session["status"] == "expiry_pending"
    assert len(broker.bodies) == 1 and broker.bodies[0]["qty"] == "2"
    assert broker.orders["o1"]["status"] == "canceled"
    assert all(leg["qty"] == 1 and leg["trade_id"] for leg in session["legs"])


def confirmed_expiry(session, deliveries):
    legs = {}
    for leg in session["legs"]:
        qty = leg["qty"] - leg.get("exit_qty", 0)
        if qty <= 0:
            continue
        role = leg["role"]
        shares = deliveries.get(role, 0)
        cash = -shares * leg["strike"]
        event = {"id": role, "type": "OPEXP", "quantity": qty,
                 "date": session["session_date"].isoformat()}
        if shares:
            event.update(type="OPASN" if leg["action"] == "SELL" else "OPEXC",
                         shares=shares, cash=cash, stock_activity_id=f"stock-{role}")
        legs[role] = {"quantity": qty, "shares": shares, "cash": cash, "events": [event]}
    return {"status": "confirmed", "issues": [], "legs": legs,
            "shares": sum(l["shares"] for l in legs.values()),
            "cash": sum(l["cash"] for l in legs.values())}


@pytest.mark.asyncio
@pytest.mark.parametrize("d", [MONDAY, EARLY_CLOSE])
async def test_live_expiry_keeps_stops_until_the_bell_and_waits_for_records(d, monkeypatch):
    runner, broker, feed, clock = setup_day(d, pre_close=False, min_minutes_to_close=120)
    close = calendar.close_time(d)
    original_quote = feed.quote
    def late_spike(symbol):
        if symbol.endswith("C00600000") and clock.now() >= close - timedelta(minutes=10):
            return Quote(4.88, 4.92, clock.now())
        return original_quote(symbol)
    monkeypatch.setattr(feed, "quote", late_spike)
    async def pending(s):
        assert clock.now() >= close
        return {"status": "pending", "legs": {}, "issues": ["Awaiting paper broker records"]}
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", pending)

    session = await runner.run_session(d)
    assert session["status"] == "expiry_pending" and session["realized_pnl"] is None
    assert not await store.halt_reason(key=KEY)
    assert {f["kind"] for f in session["fills"]} == {"entry", "stop"}
    stop = next(f for f in session["fills"] if f["kind"] == "stop")
    assert stop["role"] == "short_call" and datetime.fromisoformat(stop["ts"]) < close
    assert len(await broker.positions()) == 3
    orders_before = len(broker.bodies)
    await runner.run_session(d)              # restart after the bell
    assert len(broker.bodies) == orders_before


@pytest.mark.asyncio
@pytest.mark.parametrize("deliveries,state", [
    ({}, "settled"), ({"short_call": -100, "long_call": 100}, "settled"),
    ({"short_put": 100}, "shares_open")])
async def test_delayed_broker_expiry_books_once_with_effective_date(deliveries, state, monkeypatch):
    runner, broker, _, clock = setup_day(pre_close=False)
    async def evidence(s):
        if clock.now().date() == MONDAY:
            return {"status": "pending", "issues": ["Waiting for paper broker history"]}
        return confirmed_expiry(s, deliveries)
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", evidence)
    pending = await runner.run_session(MONDAY)
    orders_before = len(broker.bodies)
    assert len(pending["fills"]) == 4 and pending["status"] == "expiry_pending"
    clock.t = at(MONDAY + timedelta(days=1), 8, 0)
    await runner.recover_stale(clock.now().date())
    saved = await store.get_session(KEY, MONDAY)
    assert saved["status"] == state and saved["fills"] == pending["fills"]
    assert len(broker.bodies) == orders_before
    # A second worker reading the same pre-confirmation snapshot cannot rebook it.
    repeated = await spy_settlement.reconcile_session_expiry(pending)
    assert repeated["reconciliation"] == saved["reconciliation"]
    async with session_scope() as db:
        rows = (await db.scalars(select(TradeRecord).where(TradeRecord.strategy_key == KEY))).all()
    stocks = [t for t in rows if t.symbol == "SPY"]
    options = [t for t in rows if t.symbol != "SPY"]
    assert len(options) == 4 and all(t.status == "closed" for t in options)
    assert all(t.exit_time.date() == MONDAY for t in options)
    assert sum(t.exit_price is None and t.pnl is None for t in options) == len(deliveries)
    actual = saved["reconciliation"]["expiry"]
    if state == "shares_open":
        stock, = stocks
        assert (stock.id, stock.side, stock.quantity, stock.entry_price, stock.status) == (
            actual["stock_trade_id"], "buy", 100, 600, "open")
        assert saved["realized_pnl"] is None and saved["closed_time"] is None
        assert await store.has_unfinished(KEY)
        from app.broker import ledger
        async def no_new_fills():
            return None
        monkeypatch.setattr(ledger, "reconcile_spy_share_close", no_new_fills, raising=False)
        assert await spy_settlement.reconcile_delivered_shares(saved) == saved
        async with session_scope() as db:
            stock_row = await db.get(TradeRecord, stock.id)
            stock_row.status = "closed"
            stock_row.exit_price, stock_row.exit_time = 601.25, clock.now()
        assert (await spy_settlement.reconcile_delivered_shares(saved))["status"] == "shares_open"
        async with session_scope() as db:
            stock_row = await db.get(TradeRecord, stock.id)
            stock_row.broker_order_id = "broker-confirmed-disposal"
        sold = await spy_settlement.reconcile_delivered_shares(saved)
        option_cash = sum(f["price"] * f["qty"] * (100 if f["side"] == "SELL" else -100)
                          for f in saved["fills"])
        assert sold["status"] == "settled" and sold["realized_pnl"] == pytest.approx(option_cash - 4 + 125)
        assert not await store.has_unfinished(KEY) and len(broker.bodies) == orders_before
    else:
        assert not stocks and not await store.has_unfinished(KEY)
        option_cash = sum(f["price"] * f["qty"] * (100 if f["side"] == "SELL" else -100)
                          for f in saved["fills"])
        assert saved["realized_pnl"] == pytest.approx(option_cash + actual["cash"] - 4)
        assert saved["closed_time"] == saved["close_time"]


@pytest.mark.asyncio
async def test_legacy_expiry_review_preserves_fills_and_operator_halts(monkeypatch):
    runner, broker, feed, clock = setup_day()
    feed.no_bid = "SPY261123C00610000"
    historical = await runner.run_session(MONDAY)
    assert spy_settlement.legacy_unconfirmed(historical)
    assert await store.halt_reason(key=KEY) == historical["reason"]
    assert await store.halt_reason(key="xsp_iron_fly") is None
    actual_fills = historical["fills"]
    body_count = len(broker.bodies)
    async def confirm(s):
        return confirmed_expiry(s, {})
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", confirm)
    next_day = MONDAY + timedelta(days=1)
    clock.t = at(next_day, 8)
    await runner.recover_stale(next_day)
    settled = await store.get_session(KEY, MONDAY)
    assert settled["status"] == "settled" and settled["fills"] == actual_fills
    assert settled["legs"][2]["expiry_quantity"] == 1
    assert await store.halt_reason(key=KEY) == historical["reason"]
    assert len(broker.bodies) == body_count

    settled.update(status="error", reason="unknown opening fill", realized_pnl=None)
    await store.save(settled)
    await runner.recover_stale(next_day)
    assert (await store.get_session(KEY, MONDAY))["status"] == "error"


@pytest.mark.asyncio
async def test_paused_worker_retries_across_midnight_without_opening_next_session(monkeypatch):
    runner, broker, _, clock = setup_day(pre_close=False)
    async def after_midnight(s):
        if clock.now().date() == MONDAY:
            return {"status": "pending", "issues": ["Awaiting the next publication"]}
        return confirmed_expiry(s, {})
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", after_midnight)
    initial = await runner.run_session(MONDAY)
    assert initial["status"] == "expiry_pending"
    orders = len(broker.bodies)
    clock.t = at(MONDAY, 23, 58)
    await runner.run_forever(manage_only=True)
    assert clock.now() == at(MONDAY + timedelta(days=1), 0, 3)
    assert (await store.get_session(KEY, MONDAY))["status"] == "settled"
    assert await store.get_session(KEY, clock.now().date()) is None and len(broker.bodies) == orders


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True], ids=["verified", "unpriced"])
async def test_restart_after_entry_fills_before_trade_rows_recovers_only_broker_proof(monkeypatch, corrupt):
    runner, broker, _, clock = setup_day(pre_close=False)
    async def crash(_):
        raise InterruptedError("restart after fill commit")
    monkeypatch.setattr(runner, "_activate", crash)
    with pytest.raises(InterruptedError):
        await runner._enter(MONDAY, calendar.close_time(MONDAY))
    session = await store.get_session(KEY, MONDAY)
    fills = session["fills"]
    assert session["status"] == "entering" and len(fills) == 4
    assert all(not l.get("trade_id") for l in session["legs"])
    if corrupt:
        fills[0]["price"] = None
        await store.save(session)
    submitted = len(broker.bodies)
    async def evidence(s):
        assert not corrupt, "a missing fill price cannot be repaired from an expiry notice"
        if clock.now().date() == MONDAY:
            return {"status": "pending", "issues": ["Waiting for account activities"]}
        return confirmed_expiry(s, {})
    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", evidence)
    clock.t = at(MONDAY, 16, 5)
    pending = await runner.run_session(MONDAY)
    assert pending["status"] == "expiry_pending" and pending["realized_pnl"] is None
    clock.t = at(MONDAY + timedelta(days=1), 8)
    await runner.recover_stale(clock.now().date())
    result = await store.get_session(KEY, MONDAY)
    assert result["fills"] == fills and len(broker.bodies) == submitted
    await spy_settlement.reconcile_session_expiry(pending)
    async with session_scope() as db:
        trades = (await db.scalars(select(TradeRecord).where(TradeRecord.strategy_key == KEY))).all()
    if corrupt:
        assert result["status"] == "expiry_pending" and result["reconciliation"]["expiry"]["status"] == "ambiguous"
        assert not trades
    else:
        assert result["status"] == "settled" and result["realized_pnl"] is not None
        assert {t.id for t in trades} == {l["trade_id"] for l in result["legs"]}
        assert len(trades) == 4 and all(t.entry_time.date() == MONDAY and t.status == "closed" for t in trades)
