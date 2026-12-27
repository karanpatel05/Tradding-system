"""The in-app QQQ spread runner over a whole simulated day: fake clock, fake Tastytrade
feed, fake Alpaca paper broker (fills when the limit is marketable), real session store.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_qqq_run.db python -m pytest tests/test_qqq_spread_runner.py
"""
from __future__ import annotations

import asyncio
import itertools
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.db.base import init_db, session_scope
from app.db.models import QqqSpreadSession, TradeRecord
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread import store
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner

DAY = date(2026, 11, 23)          # a Monday, regular hours
PLAN = L.session_plan(DAY)
KEY = "qqq_test"
SHORT, LONG = L.occ_symbol(DAY, "P", 650.0), L.occ_symbol(DAY, "P", 649.0)


class FakeClock:
    def __init__(self, start: datetime):
        self.t = start

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=max(0.0, seconds))
        await asyncio.sleep(0)


def day_bars(up=True, afternoon_px=None):
    """1m bars: a first hour from 648.40 to 650.60 (green -> put spread 650/649)."""
    bars, px = [], 648.40
    t = PLAN.open
    while t < PLAN.close:
        if t < PLAN.entry:
            nxt = px + (2.2 / 59 if up else -2.2 / 59)
        else:
            nxt = afternoon_px if afternoon_px is not None else px + 0.003
        bars.append({"time": int(t.timestamp() * 1000), "open": px, "high": max(px, nxt) + .05,
                     "low": min(px, nxt) - .05, "close": nxt, "volume": 50_000.0})
        px, t = nxt, t + timedelta(minutes=1)
    return bars


class FakeFeed:
    def __init__(self, clock, bars):
        self.clock, self.bars = clock, bars
        self.quotes = {SHORT: {"bid": .44, "ask": .48, "mid": .46},
                       LONG: {"bid": .20, "ask": .22, "mid": .21}}

        self.spot_price = 652.0           # QQQ; outside the 649/650 strikes by default

    async def option_quotes(self, occs, expiry, max_age=30):
        return {o: dict(self.quotes[o]) for o in occs if o in self.quotes}

    async def spot(self, max_age=60.0):
        return self.spot_price

    async def minute_bars(self, start, end):
        lo, hi = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        now = int(self.clock.now().timestamp() * 1000)
        return [b for b in self.bars if lo <= b["time"] < hi and b["time"] + 60_000 <= now]


class FakeBroker:
    name = "fake_alpaca"

    def __init__(self, feed, *, routing=None, fill_open=True):
        self.feed, self.routing, self.fill_open = feed, routing, fill_open
        self.orders: dict[str, dict] = {}
        self.net = {SHORT: 0, LONG: 0}
        self.ids = itertools.count(1)
        self.submits: list[dict] = []
        self.cancels: list[str] = []
        self.on_submit = None          # test hook: called after each submit
        self.fail_leg_q = 0            # make the next N ledger reads raise
        self.transient_fails = 0       # next N ledger reads raise httpx.ConnectTimeout
        self.account = None            # (short, long) the ACCOUNT holds; None = ledger
        self.reject_closes = None      # detail string: Alpaca rejects every close
        self.close_flips_account_flat = False   # an external close lands at submit
        self.broker_fills = {}         # Alpaca's own expiration-close fills (or an error)

    def routing_block(self):
        return self.routing

    async def submit_spread(self, s, l, qty, price, opening):
        if self.routing:
            return {"transmitted": False, "detail": self.routing}
        if not opening and (self.reject_closes or self.close_flips_account_flat
                            or self.account == (0, 0)):
            self.submits.append({"qty": qty, "price": round(price, 2), "opening": False,
                                 "s": s, "l": l, "rejected": True})
            if self.close_flips_account_flat:
                self.account = (0, 0)
            if self.reject_closes and not self.close_flips_account_flat \
                    and self.account != (0, 0):
                return {"transmitted": False, "detail": f"rejected by Alpaca: {self.reject_closes}"}
            return {"transmitted": False, "detail": "rejected by Alpaca: position intent "
                    "mismatch, inferred: buy_to_open, specified: buy_to_close"}
        oid = f"o{next(self.ids)}"
        self.orders[oid] = {"id": oid, "status": "new", "qty": qty, "price": round(price, 2),
                            "opening": opening, "s": s, "l": l, "filled_qty": "0", "legs": []}
        self.submits.append(dict(self.orders[oid]))
        if self.on_submit:
            self.on_submit(len(self.submits))
        return {"transmitted": True, "order_id": oid}

    def _maybe_fill(self, o):
        if o["status"] != "new":
            return
        q = self.feed.quotes
        mid = q[o["s"]]["mid"] - q[o["l"]]["mid"]
        if o["opening"]:      # a credit limit fills at or below the mid credit
            ok = self.fill_open and o["price"] <= round(mid, 2) + 1e-9
        else:                 # a debit limit fills at or above the mid debit
            ok = o["price"] >= round(mid, 2) - 1e-9
        sp, lp = q[o["s"]]["mid"], round(q[o["s"]]["mid"] - o["price"], 4)
        if not ok:
            return
        o.update(status="filled", filled_qty=str(o["qty"]),
                 filled_avg_price=str(-o["price"] if o["opening"] else o["price"]),
                 legs=[{"symbol": o["s"], "filled_avg_price": str(sp)},
                       {"symbol": o["l"], "filled_avg_price": str(lp)}])
        sign = 1 if o["opening"] else -1
        self.net[o["s"]] -= sign * o["qty"]
        self.net[o["l"]] += sign * o["qty"]

    async def get_order(self, oid):
        o = self.orders[oid]
        self._maybe_fill(o)
        return dict(o)

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if o["status"] == "new":
            o["status"] = "canceled"
        return dict(o)

    async def leg_quantities(self, s, l):
        if self.transient_fails:
            self.transient_fails -= 1
            import httpx
            raise httpx.ConnectTimeout("Alpaca connect timed out")
        if self.fail_leg_q:
            self.fail_leg_q -= 1
            raise RuntimeError("Alpaca ledger read timed out")
        return max(0, -self.net.get(s, 0)), max(0, self.net.get(l, 0))

    async def broker_expiration_fills(self, symbols):
        if isinstance(self.broker_fills, Exception):
            raise self.broker_fills
        return {k: dict(v) for k, v in self.broker_fills.items() if k in symbols}

    def liquidate(self, qty=1, short_px=0.14, long_px=0.06, at="2026-11-23T20:45:06Z",
                  remaining=0):
        """Alpaca's expiration risk close: the ledger (and account) drop by ``qty``
        (to ``remaining``), and the broker-origin fills appear with their prices."""
        self.net = {SHORT: -remaining, LONG: remaining}
        self.account = None
        self.broker_fills = {SHORT: {"qty": qty, "price": short_px, "filled_at": at,
                                     "order_ids": ["liq-1"]},
                             LONG: {"qty": -qty, "price": long_px, "filled_at": at,
                                    "order_ids": ["liq-1"]}}

    async def account_leg_quantities(self, s, l):
        if self.account is not None:
            return self.account
        return max(0, -self.net.get(s, 0)), max(0, self.net.get(l, 0))

    async def working_orders(self, symbols):
        return [dict(o) for o in self.orders.values()
                if o["status"] == "new" and {o["s"], o["l"]} & symbols]


def make(clock, feed, broker, max_contracts=1, fees_per_contract=0.0, entry_price="mid",
         improve_cents=0, hold_to_expiry=False, pin_band=0.15):
    # Fees 0 here: these tests pin gross P&L; the ADR-0012 estimate is tested in
    # test_qqq_fees.
    # entry_price "mid": these tests pin the mid credit (0.25); the natural entry is
    # tested in test_qqq_natural_entry.
    # improve_cents 0: these tests pin the plain natural; the +1c first order is tested in
    # test_qqq_entry_improvement.
    # hold_to_expiry False: these tests pin the 15:50 close; ADR-0022's hold path is
    # tested in test_qqq_hold_runner.
    params = QqqSpreadParams(max_contracts=max_contracts, fees_per_contract=fees_per_contract,
                             entry_price=entry_price, improve_cents=improve_cents,
                             hold_to_expiry=hold_to_expiry, pin_band=pin_band)
    journal: list[str] = []
    alerts: list[str] = []

    async def log_fn(msg, **kw):
        journal.append(msg)

    async def alert_fn(kind, msg, data):
        alerts.append(msg)

    r = QqqSpreadRunner(KEY, params, feed, broker, clock, store=store,
                        alert_fn=alert_fn, log_fn=log_fn)
    r.journal, r.alerts = journal, alerts
    return r


@pytest_asyncio.fixture(autouse=True)
async def clean_db():
    await init_db()
    async with session_scope() as s:
        for row in (await s.execute(select(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == KEY))).scalars():
            await s.delete(row)
        for row in (await s.execute(select(TradeRecord).where(
                TradeRecord.strategy_key == KEY))).scalars():
            await s.delete(row)
    yield


async def run_until(r, clock, until: datetime, max_steps=400):
    await r.startup()
    for _ in range(max_steps):
        if clock.now() >= until:
            return
        await r.step()
    raise AssertionError("runner did not reach the target time")


async def trades():
    async with session_scope() as s:
        return (await s.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY).order_by(TradeRecord.id))).scalars().all()


@pytest.mark.asyncio
async def test_full_day_hold_then_final_close():
    clock = FakeClock(PLAN.open + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)

    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open", sess
    assert broker.submits[0]["opening"] and broker.submits[0]["price"] == 0.25   # mid credit
    assert sess["data"]["signal"]["right"] == "P"
    assert (sess["data"]["signal"]["short_symbol"], sess["data"]["signal"]["long_symbol"]) \
        == (SHORT, LONG)
    tr = await trades()
    assert [(t.symbol, t.side, t.status, t.transmitted) for t in tr] == [
        (SHORT, "sell", "open", True), (LONG, "buy", "open", True)]

    # afternoon: the short strike comes under pressure. With no model exit nothing
    # closes before 15:50, however the spread trades.
    feed.quotes = {SHORT: {"bid": .85, "ask": .90, "mid": .875},
                   LONG: {"bid": .30, "ask": .34, "mid": .32}}
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and "checkpoint" not in sess["data"]
    assert [o for o in broker.submits if not o["opening"]] == []
    feed.quotes = {SHORT: {"bid": .05, "ask": .07, "mid": .06},
                   LONG: {"bid": .01, "ask": .03, "mid": .02}}

    await run_until(r, clock, PLAN.close)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", sess
    closing = [o for o in broker.submits if not o["opening"]]
    assert closing and closing[-1]["price"] <= 1.0
    assert broker.net == {SHORT: 0, LONG: 0}
    tr = await trades()
    assert all(t.status == "closed" for t in tr)
    # sold for 0.25, bought back for the filled debit: P&L = (0.25 - debit) * 100
    debit = sess["data"]["exit_debit"]
    assert sess["realized_pnl"] == pytest.approx((0.25 - debit) * 100, abs=0.01)
    assert not r.alerts


@pytest.mark.asyncio
async def test_xsp_fly_halt_does_not_block_qqq_entry():
    from app.strategies.iron_fly import store as fly_store

    await fly_store.set_halt("XSP order awaiting review", key="xsp_iron_fly")
    try:
        clock = FakeClock(PLAN.open + timedelta(minutes=5))
        feed = FakeFeed(clock, day_bars())
        broker = FakeBroker(feed)
        await run_until(make(clock, feed, broker), clock, PLAN.entry + timedelta(minutes=11))
        assert (await store.get_session(KEY, DAY))["status"] == "open"
        assert broker.submits[0]["opening"]
        assert await fly_store.halt_reason(key="xsp_iron_fly") == "XSP order awaiting review"
    finally:
        await fly_store.clear_halt(key="xsp_iron_fly")


@pytest.mark.asyncio
async def test_late_start_records_missed_and_sends_nothing():
    clock = FakeClock(PLAN.entry + timedelta(minutes=15))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await r.startup()
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "missed" and broker.submits == []


@pytest.mark.asyncio
async def test_a_broker_that_cannot_route_skips_without_orders():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, routing="Alpaca LIVE keys are not configured")
    r = make(clock, feed, broker)
    await r.startup()
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "keys are not configured" in sess["reason"]
    assert broker.submits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("max_contracts", [1, 2])
async def test_size_is_max_contracts(max_contracts):
    """Every entry is max_contracts spreads: no capital allocation is read at all."""
    import inspect
    assert "capital_fn" not in inspect.signature(QqqSpreadRunner).parameters
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=max_contracts)
    await r.startup()
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open", sess
    assert [o["qty"] for o in broker.submits if o["opening"]] == [max_contracts]
    assert sess["data"]["open_qty"] == max_contracts
    assert [t.quantity for t in await trades()] == [max_contracts, max_contracts]


@pytest.mark.asyncio
async def test_max_contracts_zero_skips_without_orders():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=0)
    await r.startup()
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "max_contracts is 0" in sess["reason"]
    assert broker.submits == []


@pytest.mark.asyncio
async def test_unfilled_entry_is_cancelled_at_the_deadline():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "entry_unfilled" in sess["reason"]
    assert all(o["status"] == "canceled" for o in broker.orders.values())
    assert await trades() == []


@pytest.mark.asyncio
async def test_reprice_is_cancel_then_resubmit():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    r = make(clock, feed, broker)

    def market_moves(n):
        if n == 1:          # right after the first order: mid credit drops to 0.21
            feed.quotes[SHORT] = {"bid": .40, "ask": .44, "mid": .42}
            broker.fill_open = True
    broker.on_submit = market_moves
    await r.startup()
    await r.step()
    # Final rule: re-priced at the NEW exact mid (0.21) after the 3 s replace guard,
    # at the same 1 lot (no size re-cut on a smaller credit).
    assert [o["price"] for o in broker.submits] == [0.25, 0.21]
    assert [o["qty"] for o in broker.submits] == [1, 1]
    assert broker.cancels[0] == "o1"
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_restart_mid_entry_cancels_and_trusts_the_broker():
    clock = FakeClock(PLAN.entry + timedelta(minutes=2))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    sess = await store.create_session(KEY, DAY, status="entering", data={
        "signal": {"short_symbol": SHORT, "long_symbol": LONG}, "limit_credit": 0.25})
    await broker.submit_spread(SHORT, LONG, 1, 0.25, True)          # resting at Alpaca
    r = make(clock, feed, broker)
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert broker.cancels == ["o1"]
    assert sess["status"] == "skipped" and "entry_unfilled" in sess["reason"]


@pytest.mark.asyncio
async def test_stopping_the_worker_cancels_its_working_order():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    r = make(clock, feed, broker)
    submitted = asyncio.Event()
    broker.on_submit = lambda n: submitted.set()
    real_sleep = clock.sleep

    async def slow_sleep(seconds):          # let the test cancel mid-chase
        await real_sleep(seconds)
        await asyncio.sleep(0.01)
    clock.sleep = slow_sleep
    await r.startup()
    task = asyncio.create_task(r.step())
    await asyncio.wait_for(submitted.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.orders["o1"]["status"] == "canceled"


async def run_like_forever(r, clock, until, max_steps=600):
    """run_forever's error handling (log, back off, retry) without the endless loop."""
    from app.strategies.qqq_credit_spread.runner import ERROR_BACKOFF
    await r.startup()
    for _ in range(max_steps):
        if clock.now() >= until:
            return
        try:
            await r.step()
        except Exception:  # noqa: BLE001
            await clock.sleep(ERROR_BACKOFF)
    raise AssertionError("runner did not reach the target time")


@pytest.mark.asyncio
async def test_ledger_errors_at_entry_settle_and_final_close_still_end_flat():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    broker.fail_leg_q = 1                     # the read right after the entry fill fails
    await run_like_forever(r, clock, PLAN.entry + timedelta(minutes=12))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open", sess     # resolved on the next step, not re-entered
    assert len([o for o in broker.submits if o["opening"]]) == 1
    assert [t.status for t in await trades()] == ["open", "open"]

    await run_like_forever(r, clock, PLAN.final_close - timedelta(seconds=1))
    broker.fail_leg_q = 1                     # the final close's first ledger read fails
    await run_like_forever(r, clock, PLAN.close)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", sess
    assert broker.net == {SHORT: 0, LONG: 0}
    assert all(t.status == "closed" for t in await trades())


@pytest.mark.asyncio
async def test_entry_guard_blocks_new_entries_only():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    r.entry_guard_fn = lambda: "com.karan.spreadlive still runs with --alpaca-paper"
    await r.startup()
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "--alpaca-paper" in sess["reason"]
    assert broker.submits == []


# --- after the 15:55 deadline: transient retries and the pin-risk alert ---------------
ITM_QUOTES = {SHORT: {"bid": 1.55, "ask": 1.65, "mid": 1.60},    # spread mid 1.15 > the
              LONG: {"bid": .40, "ask": .50, "mid": .45}}          # $1.00 cap: never fills


async def open_spread_into_the_watcher(max_steps=400):
    """A day whose 15:50 close cannot fill: at 15:55 the runner is in the watcher."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    feed.quotes = dict(ITM_QUOTES)
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps)
    assert (await store.get_session(KEY, DAY))["data"]["final_close"]["done"]
    return clock, feed, broker, r


def alerts_with(r, text):
    return [a for a in r.alerts if text in a]


@pytest.mark.asyncio
async def test_a_close_capped_at_the_width_that_cannot_fill_alerts_not_flat_once():
    """2026-12-02: the 15:50 close of a deep-ITM call spread went out at a $1.00 debit,
    the spread width (the cap stays by design), and never filled. The backstop is a
    human: exactly one "NOT flat" alert at the 15:55 deadline, and the close order is
    left working (cancel_at_deadline=False) so it can still fill before the bell."""
    clock, feed, broker, r = await open_spread_into_the_watcher()
    deadline = f"{PLAN.close_deadline:%H:%M}"
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] in ("open", "closing")              # still holding the spread
    closes = closing_submits(broker)
    assert closes and max(c["price"] for c in closes) == pytest.approx(1.00)  # the width
    assert all(c["price"] <= 1.00 + 1e-9 for c in closes)     # never above the cap
    assert sess["data"]["final_close"]["status"] == "working_at_deadline"
    oid = sess["data"]["closes"][-1]["working_order_id"]      # the final close's own order
    assert broker.orders[oid]["status"] == "new" and oid not in broker.cancels  # not cancelled
    not_flat = alerts_with(r, "NOT flat")
    assert len(not_flat) == 1 and f"NOT flat at {deadline} ET" in not_flat[0]
    assert alerts_with(r, "REJECTED") == []
    await run_until(r, clock, PLAN.close, max_steps=600)      # the watcher, to the bell
    assert len(alerts_with(r, "NOT flat")) == 1               # never repeated


@pytest.mark.asyncio
async def test_watcher_timeout_then_recovery_does_not_alert():
    clock, feed, broker, r = await open_spread_into_the_watcher()
    broker.transient_fails = 3                       # ~35 s of ConnectTimeouts, then fine
    await run_until(r, clock, PLAN.close)            # raises if anything escapes the step
    assert alerts_with(r, "cannot reach Alpaca") == []
    assert alerts_with(r, "step failed") == []
    assert any("reached Alpaca again after 3" in m for m in r.journal)
    assert sum("Alpaca read failed (ConnectTimeout)" in m for m in r.journal) == 3


@pytest.mark.asyncio
async def test_sustained_watcher_failure_alerts_once():
    clock, feed, broker, r = await open_spread_into_the_watcher()
    broker.transient_fails = 10_000                  # Alpaca unreachable to the bell
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert len(alerts_with(r, "cannot reach Alpaca")) == 1
    assert alerts_with(r, "step failed") == []


@pytest.mark.asyncio
async def test_a_genuine_ledger_error_is_not_swallowed():
    clock, feed, broker, r = await open_spread_into_the_watcher()
    broker.fail_leg_q = 1                            # RuntimeError: not a network blip
    with pytest.raises(RuntimeError):
        await run_until(r, clock, PLAN.close)


@pytest.mark.asyncio
async def test_pin_between_strikes_alerts_once_per_checkpoint():
    clock, feed, broker, r = await open_spread_into_the_watcher()
    feed.spot_price = 649.40                         # strictly between 649 and 650
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    pins = alerts_with(r, "PIN RISK")
    assert len(pins) == 2, pins
    assert "at 15:55 ET" in pins[0] and "at 15:59 ET" in pins[1]
    assert "649.40" in pins[0] and "650/649" in pins[0] and "1 spread" in pins[0]
    sess = await store.get_session(KEY, DAY)
    assert set(sess["data"]["pin_alerts"]) == {"15:55", "15:59"}


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [652.0, 649.0, 650.0, 640.0])
async def test_no_pin_alert_outside_or_on_the_strikes(price):
    clock, feed, broker, r = await open_spread_into_the_watcher()
    feed.spot_price = price
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert alerts_with(r, "PIN RISK") == []


@pytest.mark.asyncio
async def test_pin_alert_survives_a_refused_save():
    """BACKEND's store refuses to overwrite settled/shares_open rows (#32): a refused
    flag write must neither break the watcher nor repeat the alert."""
    clock, feed, broker, r = await open_spread_into_the_watcher()
    feed.spot_price = 649.40
    real_save = store.save

    class RefusingStore:
        def __getattr__(self, name):
            return getattr(store, name)

        async def save(self, sess):
            if "pin_alerts" in sess["data"]:
                raise ValueError("session is settled: refusing to overwrite")
            await real_save(sess)
    r.store = RefusingStore()
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert len(alerts_with(r, "PIN RISK")) == 2      # one per checkpoint, no repeats


class _SplitFillBroker:
    """Order 1 fills 1 lot then is cancelled at a re-price; order 2 fills the other 2."""
    def __init__(self):
        self.submits = []
        self.orders = {
            "a": {"id": "a", "status": "partially_filled", "filled_qty": "1",
                  "filled_avg_price": "-0.25",
                  "legs": [{"symbol": SHORT, "filled_avg_price": "0.46"},
                           {"symbol": LONG, "filled_avg_price": "0.21"}]},
            "b": {"id": "b", "status": "filled", "filled_qty": "2", "filled_avg_price": "-0.22",
                  "legs": [{"symbol": SHORT, "filled_avg_price": "0.40"},
                           {"symbol": LONG, "filled_avg_price": "0.18"}]}}

    async def submit_spread(self, s, l, qty, price, opening):
        self.submits.append((qty, round(price, 2)))
        return {"transmitted": True, "order_id": "a" if len(self.submits) == 1 else "b"}

    async def get_order(self, oid):
        return dict(self.orders[oid])

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = dict(self.orders[oid])
        o["status"] = "canceled"
        return o


@pytest.mark.asyncio
@pytest.mark.parametrize("opening", [True, False])
async def test_split_fill_leg_prices_are_quantity_weighted(opening):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed))
    r.broker = _SplitFillBroker()
    prices = iter([0.25, 0.22])

    async def reprice(attempt=0):
        return next(prices, 0.22)
    work = await r._work_order(SHORT, LONG, 3, 0.25, opening,
                               PLAN.entry + timedelta(minutes=10), reprice,
                               cancel_at_deadline=True)
    assert work["filled"] == 3 and len(work["order_ids"]) == 2
    assert work["leg_prices"][SHORT] == pytest.approx((0.46 + 2 * 0.40) / 3, abs=1e-4)
    assert work["leg_prices"][LONG] == pytest.approx((0.21 + 2 * 0.18) / 3, abs=1e-4)
    assert work["fill_price"] == pytest.approx((0.25 + 2 * 0.22) / 3, abs=1e-4)


# --- closes vs the real account: external closes, rejections, backoff ---------------
def closing_submits(broker):
    return [o for o in broker.submits if not o["opening"]]


async def open_spread_before_the_close(max_contracts=1):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=max_contracts)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_external_close_is_detected_and_nothing_is_resubmitted():
    """2026-12-03: an untagged order closed the spread at 15:45. The ledger (tagged
    orders only) still showed it open and the watcher resubmitted 267 rejected
    closes. Now the account is checked first: no close is sent, one alert."""
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.account = (0, 0)                     # closed outside the app; ledger unchanged
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert closing_submits(broker) == []
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and sess["reason"].startswith("closed outside the app")
    assert len(alerts_with(r, "closed outside the app")) == 1
    assert alerts_with(r, "REJECTED") == [] and alerts_with(r, "NOT flat") == []
    # Not booked by the expiry reconciler: eligible() skips this "error" reason.
    from app.strategies.qqq_credit_spread import expiry
    assert expiry.eligible(sess, PLAN.close + timedelta(hours=20)) is False


@pytest.mark.asyncio
async def test_intent_mismatch_rejection_with_a_flat_account_stops_for_good():
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.close_flips_account_flat = True      # the external close lands as ours is sent
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert len(closing_submits(broker)) == 1
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and sess["reason"].startswith("closed outside the app")
    assert len(alerts_with(r, "closed outside the app")) == 1


@pytest.mark.asyncio
async def test_other_rejections_back_off_and_are_capped():
    from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.reject_closes = "insufficient options buying power"
    sent_at = []
    broker.on_submit = None
    real_submit = broker.submit_spread

    async def timed_submit(*a, **kw):
        if a[4] is False:
            sent_at.append(clock.now())
        return await real_submit(*a, **kw)
    broker.submit_spread = timed_submit
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert len(closing_submits(broker)) == CLOSE_MAX_REJECTS          # 1 + 3 re-attempts
    gaps = [(b - a).total_seconds() for a, b in zip(sent_at, sent_at[1:])]
    assert gaps[0] >= 15 and gaps[1] >= 30 and gaps[2] >= 60, gaps
    assert len(alerts_with(r, "no more re-attempts")) == 1
    assert len(alerts_with(r, "REJECTED")) == 1 and alerts_with(r, "NOT flat") == []


@pytest.mark.asyncio
async def test_close_never_exceeds_what_the_account_holds():
    clock, feed, broker, r = await open_spread_before_the_close(max_contracts=2)
    broker.account = (1, 1)                     # 1 of the 2 closed outside the app
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30))
    assert [o["qty"] for o in closing_submits(broker)][:1] == [1]
    # One alert (not just a log line), even if the close is re-attempted.
    assert len(alerts_with(r, "closing only what the account holds")) == 1
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert len(alerts_with(r, "closing only what the account holds")) == 1



@pytest.mark.asyncio
async def test_reject_backoff_and_cap_reset_on_the_next_session_day():
    """The runner lives across days: yesterday's 4 rejects must not block today."""
    from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.reject_closes = "insufficient options buying power"
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    assert r._close_rejects == CLOSE_MAX_REJECTS and r._close_cap_alerted
    # Same runner instance, next trading day (Tue 2026-11-24) before its entry.
    nxt = L.session_plan(date(2026, 11, 24))
    clock.t = nxt.open
    await r.step()                          # sleeps until 10:30, after the reset
    assert r._close_day == nxt.day
    assert r._close_rejects == 0 and r._close_retry_at is None and not r._close_cap_alerted


@pytest.mark.asyncio
async def test_unreadable_account_falls_back_to_the_ledger_and_still_closes():
    clock, feed, broker, r = await open_spread_before_the_close()

    async def account_down(s, l):
        import httpx
        raise httpx.ConnectTimeout("positions read timed out")
    broker.account_leg_quantities = account_down
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30))
    assert [o["qty"] for o in closing_submits(broker)][:1] == [1]   # sent on the ledger
    assert any("account positions unreadable" in m for m in r.journal)



# --- CODE REVIEWER probes on #50 ------------------------------------------------------
MISMATCH = ("position intent mismatch, inferred: buy_to_open, specified: buy_to_close")


@pytest.mark.asyncio
async def test_probe_failed_recheck_after_mismatch_cannot_bypass_the_cap():
    """Probe 1/2: after an intent-mismatch rejection the account re-check raises (a
    timeout or 429) every time. The cap must still hold: <= CLOSE_MAX_REJECTS."""
    import httpx
    from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.reject_closes = MISMATCH              # account still shows the legs
    state = {"just_rejected": False}
    real_submit, real_account = broker.submit_spread, broker.account_leg_quantities

    async def submit(*a, **kw):
        out = await real_submit(*a, **kw)
        if a[4] is False and not out.get("transmitted"):
            state["just_rejected"] = True
        return out

    async def account(s, l):
        if state["just_rejected"]:
            state["just_rejected"] = False
            raise httpx.ConnectTimeout("positions read timed out")   # the re-check
        return await real_account(s, l)
    broker.submit_spread, broker.account_leg_quantities = submit, account
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    assert len(closing_submits(broker)) <= CLOSE_MAX_REJECTS
    assert alerts_with(r, "step failed") == []
    sess = await store.get_session(KEY, DAY)
    assert not str(sess["reason"]).startswith("closed outside the app")   # never proven flat


@pytest.mark.asyncio
async def test_probe_persistently_unreadable_account_still_closes_and_reaches_after_close():
    """Probe 2: GET /v2/positions fails all afternoon. The close still goes out on
    the ledger, there's no 'step failed' storm, and the after-close path still runs."""
    import httpx
    clock, feed, broker, r = await open_spread_before_the_close()
    feed.quotes = dict(ITM_QUOTES)               # the close can't fill: stays open

    async def down(s, l):
        raise httpx.ConnectTimeout("positions read timed out")
    broker.account_leg_quantities = down
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=800)
    assert len(closing_submits(broker)) >= 1
    assert alerts_with(r, "step failed") == []
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and sess["reason"] == "position still open after the close"
    assert len(alerts_with(r, "still open after the close")) == 1


@pytest.mark.asyncio
async def test_a_single_flat_read_is_not_enough_to_call_it_closed_outside():
    """Probe 3: flat on the first read, the legs back on the confirming read (a blip
    or an empty reply): no 'closed outside', the close is sent."""
    clock, feed, broker, r = await open_spread_before_the_close()
    reads = iter([(0, 0)])
    real_account = broker.account_leg_quantities

    async def account(s, l):
        nxt = next(reads, None)
        return nxt if nxt is not None else await real_account(s, l)
    broker.account_leg_quantities = account
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30))
    assert [o["qty"] for o in closing_submits(broker)][:1] == [1]
    assert alerts_with(r, "closed outside the app") == []


@pytest.mark.asyncio
async def test_the_cap_and_backoff_gate_every_submit_inside_close():
    """A rerun of the 15:50 close (after an error) respects the cap like the watcher."""
    from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
    clock, feed, broker, r = await open_spread_before_the_close()
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1))
    r._close_day = PLAN.day
    r._close_rejects = CLOSE_MAX_REJECTS          # today's cap already reached
    sess = await store.get_session(KEY, DAY)
    await r.do_final_close(PLAN, sess)
    assert closing_submits(broker) == []
    assert alerts_with(r, "NOT flat") == [] and alerts_with(r, "REJECTED") == []
    r._close_rejects, r._close_retry_at = 1, clock.now() + timedelta(seconds=30)
    assert await r._close(PLAN, sess, deadline=PLAN.close_deadline,
                          cancel_at_deadline=False) == "backoff"
    assert closing_submits(broker) == []



# --- Alpaca's own expiration risk close (origin broker / options_expiration) ---------
LIQ = "closed by Alpaca expiration liquidation"


@pytest.mark.asyncio
async def test_liquidation_before_the_close_is_booked_at_alpacas_fill_prices():
    clock, feed, broker, r = await open_spread_before_the_close()
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))   # 15:45
    broker.liquidate()                                   # Alpaca closes at 15:45:06
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["reason"].startswith(LIQ + " at 15:45 ET @ 0.08")
    assert sess["data"]["exit_debit"] == 0.08
    # Sold for 0.25 (0.46 / 0.21), bought back 0.14 / sold 0.06: (0.25 - 0.08) x 100.
    assert sess["realized_pnl"] == pytest.approx(17.0, abs=0.01)
    tr = await trades()
    assert [(t.status, t.exit_price) for t in tr] == [("closed", 0.14), ("closed", 0.06)]
    assert closing_submits(broker) == []
    assert len(alerts_with(r, LIQ)) == 1
    assert alerts_with(r, "closed outside") == [] and alerts_with(r, "NOT flat") == []


@pytest.mark.asyncio
async def test_liquidation_while_watching_is_booked_not_at_the_last_limit():
    clock, feed, broker, r = await open_spread_into_the_watcher()      # close at $1.00 cap
    broker.liquidate(short_px=1.20, long_px=0.15, at="2026-11-23T20:57:00Z")
    for o in broker.orders.values():                     # Alpaca cancels our resting close
        if o["status"] == "new":
            o["status"] = "canceled"
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["reason"].startswith(LIQ + " at 15:57 ET @ 1.05")
    tr = await trades()
    assert [t.exit_price for t in tr] == [1.20, 0.15]    # Alpaca's prices, not 1.00
    assert len(alerts_with(r, LIQ)) == 1


@pytest.mark.asyncio
async def test_a_liquidation_fill_without_a_price_is_alerted_and_never_closed_unpriced():
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.liquidate()
    broker.broker_fills = ValueError("broker close liq-1 QQQ...P00650000 has no fill price")
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and sess["reason"].startswith(LIQ + ", but a fill has no price")
    assert [t.status for t in await trades()] == ["open", "open"]     # left for hand booking
    assert len(alerts_with(r, "has no price")) == 1 and closing_submits(broker) == []


@pytest.mark.asyncio
async def test_flat_ledger_without_a_broker_fill_keeps_the_old_flat_path():
    clock, feed, broker, r = await open_spread_before_the_close()
    broker.net = {SHORT: 0, LONG: 0}                     # e.g. the kill switch flattened it
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["reason"] == "already flat at Alpaca"
    assert alerts_with(r, LIQ) == []


@pytest.mark.asyncio
async def test_a_whole_account_liquidation_is_capped_at_the_apps_own_position():
    clock, feed, broker, r = await open_spread_before_the_close()      # the app holds 1
    broker.liquidate(qty=51)                             # Alpaca closed 51 on the account
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["broker_liquidation"]["qty"] == 1
    assert sess["realized_pnl"] == pytest.approx(17.0, abs=0.01)



@pytest.mark.asyncio
async def test_a_capped_or_backed_off_close_never_cancels_a_resting_order():
    """CODE REVIEWER nit on #50: the gate runs before the cancel loop."""
    from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
    clock, feed, broker, r = await open_spread_before_the_close()
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1))
    sess = await store.get_session(KEY, DAY)
    await broker.submit_spread(SHORT, LONG, 1, 0.99, False)   # a resting close
    resting = [o for o in broker.orders.values() if o["status"] == "new"]
    r._close_day, r._close_rejects = PLAN.day, CLOSE_MAX_REJECTS
    assert await r._close(PLAN, sess, deadline=PLAN.close_deadline,
                          cancel_at_deadline=False) == "capped"
    r._close_rejects, r._close_retry_at = 1, clock.now() + timedelta(seconds=30)
    assert await r._close(PLAN, sess, deadline=PLAN.close_deadline,
                          cancel_at_deadline=False) == "backoff"
    assert all(o["status"] == "new" for o in resting) and broker.cancels == []



@pytest.mark.asyncio
async def test_replay_of_2026_12_03_51_spreads_liquidated_at_014_006_booked_exactly():
    """Today: 51 x 669/668P sold at 0.40 (2.19 / 1.79), Alpaca closed all 51 at 15:45:06
    buying the short at 0.14 and selling the long at 0.06 (0.08 debit)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {SHORT: {"bid": 2.18, "ask": 2.20, "mid": 2.19},
                   LONG: {"bid": 1.78, "ask": 1.80, "mid": 1.79}}
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=51)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 51
    assert sess["data"]["filled_credit"] == 0.40
    assert sess["data"]["filled_credit_source"] == "fill"     # Alpaca reported the fill price
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))
    broker.liquidate(qty=51, short_px=0.14, long_px=0.06, at="2026-11-23T20:45:06.781Z")
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed"
    assert sess["reason"] == ("closed by Alpaca expiration liquidation at 15:45 ET @ 0.08 "
                              "debit; P&L $+1,632.00")
    assert sess["realized_pnl"] == 1632.00                  # 51 x (0.40 - 0.08) x 100
    tr = await trades()
    assert [(t.side, t.quantity, t.entry_price, t.exit_price, t.pnl, t.status) for t in tr] == [
        ("sell", 51.0, 2.19, 0.14, 10455.0, "closed"),     # 51 x (2.19 - 0.14) x 100
        ("buy", 51.0, 1.79, 0.06, -8823.0, "closed")]       # 51 x (0.06 - 1.79) x 100
    assert closing_submits(broker) == [] and len(alerts_with(r, LIQ)) == 1


@pytest.mark.asyncio
async def test_partial_liquidation_books_its_part_and_closes_the_rest_at_1550():
    """Alpaca closes 1 of 2 at 15:45 (its fill stays in the order history). At 15:50 the
    runner books that 1 at Alpaca's prices and closes only the other 1 itself; the
    broker fill is never booked twice."""
    clock, feed, broker, r = await open_spread_before_the_close(max_contracts=2)
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))
    broker.liquidate(qty=1, remaining=1)                     # Alpaca closes 1 of the 2
    feed.quotes = {SHORT: {"bid": .05, "ask": .07, "mid": .06},
                   LONG: {"bid": .01, "ask": .03, "mid": .02}}
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["open_qty"] == 0
    assert sess["data"]["broker_liquidation"]["qty"] == 1     # booked once, not twice
    assert [o["qty"] for o in closing_submits(broker)] == [1] # the app closed only 1
    assert len(alerts_with(r, "1 still open")) == 1
    # 1 lot: (0.25 - 0.08) x 100 = 17; the other: (0.25 - its own close debit) x 100.
    own = sess["data"]["exit_debit"]
    assert sess["realized_pnl"] == pytest.approx(17.0 + (0.25 - own) * 100, abs=0.02)
    rows = await trades()
    assert [t.status for t in rows] == ["closed", "closed"]
    # Both tranches on one row each: full 2 lots at the blended exit, P&L consistent.
    assert [t.quantity for t in rows] == [2.0, 2.0]
    assert sess["data"]["leg_quantity"] == {str(t.id): 2 for t in rows}
    for t, sign in zip(rows, (1, -1)):
        assert t.pnl == pytest.approx(sign * (t.entry_price - t.exit_price) * 200, abs=0.02)
    assert sum(t.pnl for t in rows) == pytest.approx(sess["realized_pnl"], abs=0.01)



@pytest.mark.asyncio
async def test_two_liquidation_sweeps_each_book_at_their_own_price():
    """Alpaca reports its liquidation fills as one running average per leg. Sweep 1
    closes 1 of 3 at 0.14/0.06; sweep 2 closes the other 2 at 0.26/0.12, reported as
    3 at avg 0.22/0.10. Sweep 2 is booked at 0.26/0.12, not at the running average."""
    clock, feed, broker, r = await open_spread_before_the_close(max_contracts=3)
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))   # 15:45
    broker.net = {SHORT: -2, LONG: 2}
    broker.broker_fills = {
        SHORT: {"qty": 1, "price": 0.14, "notional": 0.14, "filled_at": "2026-11-23T20:45:06Z", "order_ids": ["liq-1"]},
        LONG: {"qty": -1, "price": 0.06, "notional": 0.06, "filled_at": "2026-11-23T20:45:06Z", "order_ids": ["liq-1"]}}
    feed.quotes = dict(ITM_QUOTES)                       # the app's close for 2 rests
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1))
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["broker_liquidation"]["qty"] == 1           # sweep 1, at 15:50
    assert sess["realized_pnl"] == pytest.approx(17.0, abs=0.01)    # (0.32 - 0.15) x 100
    resting = [o for o in broker.orders.values() if o["status"] == "new" and not o["opening"]]
    assert len(resting) == 1 and resting[0]["qty"] == 2
    resting[0]["status"] = "canceled"                    # Alpaca cancels it to liquidate
    broker.net = {SHORT: 0, LONG: 0}
    broker.broker_fills = {
        SHORT: {"qty": 3, "price": 0.22, "notional": 0.66, "filled_at": "2026-11-23T20:47:10Z", "order_ids": ["liq-1", "liq-2"]},
        LONG: {"qty": -3, "price": 0.10, "notional": 0.30, "filled_at": "2026-11-23T20:47:10Z", "order_ids": ["liq-1", "liq-2"]}}
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["broker_liquidation"]["qty"] == 3
    assert (sess["data"]["broker_liquidation"]["short_notional"],
            sess["data"]["broker_liquidation"]["long_notional"]) == (0.66, 0.30)
    assert [o["qty"] for o in closing_submits(broker)] == [2]       # only the rested close
    # 17 + 2 x ((0.46 - 0.26) - (0.21 - 0.12)) x 100 = 17 + 22 (the average would give 43)
    assert sess["realized_pnl"] == pytest.approx(39.0, abs=0.01)
    rows = await trades()
    assert [(t.quantity, t.exit_price) for t in rows] == [(3.0, 0.22), (3.0, 0.1)]
    assert sum(t.pnl for t in rows) == pytest.approx(39.0, abs=0.01)
    assert len(alerts_with(r, "@ 0.14 debit")) == 1                 # sweep 2: 0.26 - 0.12


# --- CODE REVIEWER probe on #51 (pr51-probe.md, verbatim) ----------------------------
@pytest.mark.asyncio
async def test_partial_liquidation_then_app_close_books_each_part_at_its_own_price():
    clock, feed, broker, r = await open_spread_before_the_close(max_contracts=2)
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))   # 15:45
    broker.net = {SHORT: -1, LONG: 1}                    # Alpaca liquidates 1 of 2
    broker.broker_fills = {
        SHORT: {"qty": 1, "price": 0.14, "filled_at": "2026-11-23T20:45:06Z", "order_ids": ["liq-1"]},
        LONG: {"qty": -1, "price": 0.06, "filled_at": "2026-11-23T20:45:06Z", "order_ids": ["liq-1"]}}
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=600)
    sess = await store.get_session(KEY, DAY)
    assert [(o["qty"]) for o in closing_submits(broker)] == [1]          # holds today
    assert sess["data"].get("broker_liquidation", {}).get("qty") == 1    # FAILS today: None
    assert sess["realized_pnl"] == pytest.approx(17.0 + 0.0, abs=0.01)   # FAILS today: 0.0
    assert len(alerts_with(r, "expiration liquidation")) == 1            # FAILS today: 0


@pytest.mark.asyncio
async def test_watcher_partial_liquidation_and_late_own_fill_book_each_once_same_pass():
    """Suspected double booking (CODE REVIEWER): while watching, Alpaca liquidates 1 of
    2 and the app's resting close for the other 1 fills. One pass books Alpaca's 1 at
    its prices and settles the app's 1 at its own fill; nothing is booked twice."""
    clock, feed, broker, r = await open_spread_before_the_close(max_contracts=2)
    feed.quotes = dict(ITM_QUOTES)                       # the 15:50 close (qty 2) rests
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1))
    resting = [o for o in broker.orders.values() if o["status"] == "new" and not o["opening"]]
    assert len(resting) == 1 and resting[0]["qty"] == 2
    # Alpaca liquidates 1 (cancelling and the app re-sending isn't modelled): the resting
    # order is treated as having filled the OTHER 1 at its 1.00 limit.
    o = resting[0]
    o.update(status="filled", qty=1, filled_qty="1", filled_avg_price="1.0",
             legs=[{"symbol": SHORT, "filled_avg_price": "1.60"},
                   {"symbol": LONG, "filled_avg_price": "0.60"}])
    broker.net = {SHORT: 0, LONG: 0}
    broker.broker_fills = {
        SHORT: {"qty": 1, "price": 1.20, "filled_at": "2026-11-23T20:56:00Z", "order_ids": ["liq-2"]},
        LONG: {"qty": -1, "price": 0.15, "filled_at": "2026-11-23T20:56:00Z", "order_ids": ["liq-2"]}}
    sess = await store.get_session(KEY, DAY)
    await r._watch_once(PLAN, sess, clock.now())         # ONE pass
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["open_qty"] == 0
    assert sess["data"]["broker_liquidation"]["qty"] == 1
    # Alpaca's lot: (0.25 - 1.05) x 100 = -80; the app's lot: (0.25 - 1.00) x 100 = -75.
    assert sess["realized_pnl"] == pytest.approx(-155.0, abs=0.01)
    await r._watch_once(PLAN, sess, clock.now())         # a later pass changes nothing
    assert (await store.get_session(KEY, DAY))["realized_pnl"] == pytest.approx(-155.0, abs=0.01)


# --- the runner never saves a stale copy over the expiry reconciler's writes ---------
PRIOR = date(2026, 11, 20)


async def _db_update(d, **fields):
    async with session_scope() as s:
        row = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == KEY,
            QqqSpreadSession.session_date == d))).scalars().first()
        for k, v in fields.items():
            if k == "data":
                row.data = {**(row.data or {}), **v}
            else:
                setattr(row, k, v)


async def _prior_day_open_row():
    sess = await store.create_session(KEY, PRIOR, status="open", data={
        "signal": {"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                   "short_strike": 650.0, "long_strike": 649.0},
        "open_qty": 1, "filled_credit": 0.25})
    return sess


@pytest.mark.asyncio
async def test_resolve_stale_keeps_what_expiry_wrote_after_the_copy_was_read():
    """BACKEND minor: _resolve_stale saved the copy read at startup, wiping
    data["expiry_alerts"] the reconciler had written since, so an alert repeated."""
    clock = FakeClock(PLAN.open)
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)                    # ledger flat, no broker fills
    r = make(clock, feed, broker)
    await _prior_day_open_row()
    [stale] = await store.unresolved_before(KEY, DAY)
    await _db_update(PRIOR, data={"expiry_alerts": ["broker activity ambiguous"]})
    await r._resolve_stale(stale)
    row = await store.get_session(KEY, PRIOR)
    assert row["status"] == "closed" and row["reason"] == "flat at Alpaca on a later start"
    assert row["data"]["expiry_alerts"] == ["broker activity ambiguous"]


@pytest.mark.asyncio
async def test_resolve_stale_leaves_a_row_expiry_already_settled():
    clock = FakeClock(PLAN.open)
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await _prior_day_open_row()
    [stale] = await store.unresolved_before(KEY, DAY)
    await _db_update(PRIOR, status="settled", reason="Broker confirmed expiration",
                     realized_pnl=12.0)
    await r._resolve_stale(stale)
    row = await store.get_session(KEY, PRIOR)
    assert (row["status"], row["realized_pnl"]) == ("settled", 12.0)
    assert r.alerts == []


@pytest.mark.asyncio
async def test_no_booked_alert_when_expiry_already_settled_the_row():
    """BACKEND minor: expiry booked the liquidation first; the runner must not send a
    "booked" info alert for a booking it didn't make."""
    clock, feed, broker, r = await open_spread_before_the_close()
    stale = await store.get_session(KEY, DAY)
    await _db_update(DAY, status="settled", reason="Broker confirmed expiration (liquidation)",
                     realized_pnl=17.0)
    broker.liquidate()
    assert await r._book_broker_liquidation(stale, SHORT, LONG) is True
    assert alerts_with(r, LIQ) == []
    assert stale["status"] == "settled"                # copy refreshed: callers stop
    assert (await store.get_session(KEY, DAY))["realized_pnl"] == 17.0


@pytest.mark.asyncio
async def test_no_booked_alert_when_expiry_wins_the_race_before_our_save():
    """The row is still holding at our check, but expiry settles it (and closes the leg
    records) before our save: booked == 0, our save is refused, no alert."""
    clock, feed, broker, r = await open_spread_before_the_close()
    sess = await store.get_session(KEY, DAY)
    broker.liquidate()
    real_close = store.close_leg_trades

    class RacingStore:
        def __getattr__(self, name):
            return getattr(store, name)

        async def close_leg_trades(self, *a, **kw):
            await _db_update(DAY, status="settled", reason="Broker confirmed expiration")
            return 0.0                              # expiry already closed the records
    r.store = RacingStore()
    assert await r._book_broker_liquidation(sess, SHORT, LONG) is True
    assert alerts_with(r, LIQ) == []
    assert any("already booked by expiry" in m for m in r.journal)
    assert (await store.get_session(KEY, DAY))["status"] == "settled"
    assert real_close is store.close_leg_trades
