"""QQQ Pause/Stop manages to the close, like XSP (the user, 2026-12-16: "Manage until
close"). Pause/Stop blocks new entries; a wait with no order ends (#141's
end_entry_wait); a resting entry order is managed to fill or cancel (filled contracts
are booked and managed); an open spread is managed through the 15:50 close, the 15:55
last resort and 16:04's held handling; then the worker exits and the strategy is
"stopped". Before this, Pause/Stop cancelled the QQQ worker outright, so a resting
entry could fill unwatched and an open spread got no close until the next Start."""
import asyncio
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


def _strat():
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    return strat


async def _state(key, status):
    from app.db.base import session_scope
    from app.db.models import StrategyState
    async with session_scope() as s:
        row = await s.get(StrategyState, key)
        if row is None:
            s.add(StrategyState(key=key, name="QQQ", status=status))
        else:
            row.status = status


async def _status(key):
    from app.db.base import session_scope
    from app.db.models import StrategyState
    async with session_scope() as s:
        return (await s.get(StrategyState, key)).status


# --- the repro: pause with a session in flight keeps the worker managing it ---------------
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["entering", "open", "closing"])
async def test_pause_with_a_session_in_flight_keeps_managing_it(monkeypatch, status):
    """Pause while entering (a resting order) or open: the worker is NOT cancelled; the
    strategy goes "exiting" and keeps managing the day. On main the worker was stopped."""
    from app.engine.manager import engine_manager
    from app.services import strategy_controls
    strat = _strat()
    assert strat.managed_exit is True
    await _state(KEY, "active")
    sess = await store.create_session(KEY, DAY, status=status)
    assert sess is not None
    stopped = []

    async def stop_worker(key):
        stopped.append(key)
        return True
    monkeypatch.setattr(engine_manager, "is_running", lambda key: True)
    monkeypatch.setattr(engine_manager, "stop_worker", stop_worker)
    out = await strategy_controls.pause(strat)
    assert out["status"] == "exiting" and stopped == []
    assert await _status(KEY) == "exiting"
    assert await strat.has_unfinished_session() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "closed", "skipped", "error", "expiry_pending"])
async def test_nothing_in_flight_means_pause_stops_the_worker(monkeypatch, status):
    """A day with nothing to manage (not entered yet, done, or past the close) is not
    unfinished: Pause stops the worker as before."""
    from app.engine.manager import engine_manager
    from app.services import strategy_controls
    strat = _strat()
    await _state(KEY, "active")
    await store.create_session(KEY, DAY, status=status)
    stopped = []

    async def stop_worker(key):
        stopped.append(key)
        return True
    monkeypatch.setattr(engine_manager, "is_running", lambda key: True)
    monkeypatch.setattr(engine_manager, "stop_worker", stop_worker)
    out = await strategy_controls.pause(strat)
    assert out["status"] == "stopped" and stopped == [KEY]
    assert await strat.has_unfinished_session() is False


# --- the runner, with entries paused ------------------------------------------------------
def _paused_after(clock, at):
    async def paused():
        return clock.now() >= at
    return paused


@pytest.mark.asyncio
async def test_a_pause_during_the_entry_order_cancels_it_and_books_nothing_unfilled():
    """A resting entry order (nothing fills it) is cancelled when entries are paused,
    not chased to 15:00: the day ends skipped, no position, no further entry orders."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(seconds=20))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=5), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    opens = [o for o in broker.submits if o["opening"]]
    assert sess["status"] == "skipped" and sess["reason"].startswith("entry_unfilled")
    assert "paused" in sess["reason"]
    assert opens and all(o["status"] in ("new", "canceled") for o in opens)
    assert broker.cancels                                        # the resting order


@pytest.mark.asyncio
async def test_a_paused_open_spread_is_still_closed_at_1550():
    """Paused at 11:00 with the spread open: it is still closed at 15:50 (entries only
    are blocked)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(minutes=30))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    assert (await store.get_session(KEY, DAY))["status"] == "closed"
    assert any(not o["opening"] for o in broker.submits)          # the 15:50 close


@pytest.mark.asyncio
async def test_entries_paused_before_1030_never_enter():
    clock = FakeClock(PLAN.entry - timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry - timedelta(minutes=10))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits == []
    sess = await store.get_session(KEY, DAY)
    assert sess is None or sess["status"] in ("pending", "skipped")


class _YieldingClock(FakeClock):
    """FakeClock whose sleep yields to the loop, so a run loop that never returns
    times out instead of hanging the suite."""
    async def sleep(self, seconds):
        await super().sleep(seconds)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_the_manage_only_loop_finishes_the_open_day_then_exits():
    """manage_existing's loop: an open spread is managed to its 15:50 close and the
    worker returns (no new entry the next day)."""
    clock = _YieldingClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    entries_before = len([o for o in broker.submits if o["opening"]])
    await asyncio.wait_for(r.run_forever(manage_only=True), timeout=20)
    assert (await store.get_session(KEY, DAY))["status"] == "closed"
    assert len([o for o in broker.submits if o["opening"]]) == entries_before


@pytest.mark.asyncio
async def test_the_manage_only_loop_exits_at_once_with_nothing_in_flight():
    clock = _YieldingClock(PLAN.entry - timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await asyncio.wait_for(r.run_forever(manage_only=True), timeout=5)
    assert broker.submits == []


# --- boot: an "exiting" QQQ with a session in flight resumes managing it -------------------
@pytest.mark.asyncio
async def test_boot_resumes_an_exiting_qqq_with_its_own_store(monkeypatch):
    """main._resume_active_workers used the iron fly's store for every managed_exit
    strategy; QQQ's own has_unfinished_session decides."""
    from app import main
    from app.engine.manager import engine_manager
    strat = _strat()
    await _state(KEY, "exiting")
    await store.create_session(KEY, DAY, status="open")
    started = []

    async def start_worker(key, coro):
        started.append(key)
        coro.close()
    monkeypatch.setattr("app.strategies.registry.list_strategies", lambda: [strat])
    monkeypatch.setattr(engine_manager, "is_running", lambda key: False)
    monkeypatch.setattr(engine_manager, "start_worker", start_worker)
    await main._resume_active_workers()
    assert started == [KEY] and await _status(KEY) == "exiting"


# --- the Strategy section's checks (controls owner) ----------------------------------------
@pytest.mark.asyncio
async def test_a_pause_during_the_wait_ends_it_and_starts_no_manage_worker(monkeypatch):
    """(a) A pending day with a saved wait is not unfinished: pause stops the worker,
    end_entry_wait closes the wait as skipped, no manage worker is started."""
    from app.engine.manager import engine_manager
    from app.services import strategy_controls, strategy_summary
    monkeypatch.setattr(strategy_summary, "today_et", lambda: DAY)
    strat = _strat()
    await _state(KEY, "active")
    sess = await store.create_session(KEY, DAY)
    sess["data"]["entry_waiting"] = {"kind": "data", "why": "missing_option_quote"}
    await store.save(sess)
    started, stopped = [], []

    async def stop_worker(key):
        stopped.append(key)
        return True

    async def start_worker(key, coro):
        started.append(key)
        coro.close()
    monkeypatch.setattr(engine_manager, "is_running", lambda key: True)
    monkeypatch.setattr(engine_manager, "stop_worker", stop_worker)
    monkeypatch.setattr(engine_manager, "start_worker", start_worker)
    out = await strategy_controls.pause(strat)
    assert out["status"] == "stopped" and stopped == [KEY] and started == []
    row = await store.get_session(KEY, DAY)
    assert row["status"] == "skipped" and "entry wait" in row["reason"]


@pytest.mark.asyncio
async def test_pause_with_an_open_spread_runs_the_manage_worker_to_stopped(monkeypatch):
    """(b) The worker is not running (e.g. it died) and the spread is open: pause starts
    manage_existing, which closes the spread at 15:50 and leaves the strategy stopped."""
    from app.engine.manager import engine_manager
    from app.services import strategy_controls
    clock = _YieldingClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    strat = _strat()
    await _state(KEY, "active")
    workers = []

    async def stop_worker(key):
        return False

    async def start_worker(key, coro):
        workers.append(coro)
    monkeypatch.setattr(engine_manager, "is_running", lambda key: False)
    monkeypatch.setattr(engine_manager, "stop_worker", stop_worker)
    monkeypatch.setattr(engine_manager, "start_worker", start_worker)
    monkeypatch.setattr(strat, "build_runner", lambda: make(clock, feed, broker,
                                                            entry_price="natural"))
    out = await strategy_controls.pause(strat)
    assert out["status"] == "exiting" and await _status(KEY) == "exiting" and len(workers) == 1
    await asyncio.wait_for(workers[0], timeout=20)                # manage_existing()
    assert (await store.get_session(KEY, DAY))["status"] == "closed"
    assert await _status(KEY) == "stopped"


def test_start_is_refused_while_exiting(monkeypatch):
    """(c) start_refusal: a managed-exit QQQ that is finishing its session refuses Start."""
    from types import SimpleNamespace
    from app.services import strategy_controls
    strat = _strat()
    monkeypatch.setattr(strat, "activation_block_reason", lambda: None)
    why = strategy_controls.start_refusal(strat, SimpleNamespace(status="exiting"), True)
    assert why == "Finishing the existing QQQ session"


@pytest.mark.asyncio
async def test_a_paused_runner_closes_a_saved_wait_instead_of_resuming_it():
    """A runner that starts (or resumes) while paused finds today's saved wait: it closes
    it as skipped (no order was sent), so a later Start can never resume it late."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    sess = await store.create_session(KEY, DAY)
    sess["data"]["entry_waiting"] = {"kind": "data", "why": "missing_option_quote"}
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=35))
    row = await store.get_session(KEY, DAY)
    assert row["status"] == "skipped" and row["reason"].startswith("strategy paused during")
    assert broker.submits == []


# --- CODE REVIEWER B1/S1/S2 on #154 ---------------------------------------------------------
from tests.test_qqq_spread_runner import LONG, SHORT  # noqa: E402

GOOD = {SHORT: {"bid": .44, "ask": .48, "mid": .46}, LONG: {"bid": .20, "ask": .22, "mid": .21}}


class _Refuse429Broker(FakeBroker):
    """The first ``n`` opening submits are refused with a 429 (nothing lands)."""
    def __init__(self, feed, n, **kw):
        super().__init__(feed, **kw)
        self.n, self.refused = n, 0

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if opening and self.refused < self.n:
            self.refused += 1
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        return await super().submit_spread(s, l, qty, price, opening)


@pytest.mark.asyncio
async def test_b1_a_pause_during_a_429_backoff_never_transmits_the_entry():
    """CODE REVIEWER's probe: 4 x 429, Pause 6 s in. No opening order is ever
    transmitted after the pause; the day is skipped, no position."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _Refuse429Broker(feed, 4)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(seconds=21))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=3), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert broker.refused >= 1 and [o for o in broker.submits if o["opening"]] == []
    assert sess["status"] == "skipped" and "paused" in sess["reason"]


@pytest.mark.asyncio
async def test_b1_a_pause_at_the_reprice_never_sends_the_replacement():
    """The pause lands during the re-price's cancel of the old order - after the loop's
    pause check, right before the replacement would be transmitted: the replacement is
    never sent (the _send gate)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = FakeBroker(feed, fill_open=False)
    paused = {"on": False}
    real = feed.option_quotes

    async def quotes(occs, expiry, max_age=30.0):
        if [o for o in broker.submits if o["opening"]]:
            feed.quotes[SHORT]["bid"] = round(feed.quotes[SHORT]["bid"] + 0.01, 2)  # re-price
        return await real(occs, expiry, max_age)
    feed.option_quotes = quotes
    real_cancel = broker.cancel_confirmed

    async def cancel(oid, wait=6.0, step=0.25):
        if not paused["on"]:                     # the re-price's cancel of the old order
            paused["on"], paused["at"] = True, clock.now()
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = cancel
    sent_at = []
    broker.on_submit = lambda n: sent_at.append(clock.now())
    r = make(clock, feed, broker, entry_price="natural")

    async def is_paused():
        return paused["on"]
    r.entries_paused_fn = is_paused
    await run_until(r, clock, PLAN.entry + timedelta(minutes=3), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    sent_after = [o for o in broker.submits if o["opening"]]
    assert sess["status"] == "skipped" and "paused" in sess["reason"]
    assert all(o["status"] in ("new", "canceled") for o in sent_after)
    assert len(sent_after) == len(broker.cancels)          # every transmitted one cancelled
    assert all(t < paused["at"] for t in sent_at)          # NOTHING transmitted after it


@pytest.mark.asyncio
async def test_b1_a_pause_just_before_the_entering_save_sends_nothing():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = FakeBroker(feed)
    paused = {"on": False}
    real = feed.option_quotes

    async def quotes(occs, expiry, max_age=30.0):
        paused["on"] = True                       # flips during the clean read
        return await real(occs, expiry, max_age)
    feed.option_quotes = quotes
    r = make(clock, feed, broker, entry_price="natural")

    async def is_paused():
        return paused["on"]
    r.entries_paused_fn = is_paused
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2))
    sess = await store.get_session(KEY, DAY)
    assert broker.submits == [] and sess["reason"] == (
        "strategy paused before the entry (no order was sent)")


class _StickyCancelBroker(FakeBroker):
    """Opening cancels stay pending_cancel until ``release``; then the order is found
    filled (it filled during the sticky cancel)."""
    release = False

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if o["opening"] and not self.release:
            return {**dict(o), "status": "pending_cancel"}
        if o["opening"] and o["status"] == "new":
            o.update(status="filled", filled_qty=str(o["qty"]), filled_avg_price=str(o["price"]),
                     legs=[{"symbol": o["s"], "filled_avg_price": "0.46"},
                           {"symbol": o["l"], "filled_avg_price": str(round(0.46 - o["price"], 4))}])
            self.net[o["s"]] -= o["qty"]
            self.net[o["l"]] += o["qty"]
        return dict(o)

    async def working_orders(self, symbols):
        return [dict(o) for o in self.orders.values()
                if o["status"] == "new" and {o["s"], o["l"]} & symbols]


@pytest.mark.asyncio
async def test_s1_an_unconfirmed_paused_cancel_keeps_the_day_entering_until_settled():
    """CODE REVIEWER's probe: the paused cancel sticks (pending_cancel). The day must NOT
    be skipped (the worker would exit and a later fill go unmanaged): it stays entering
    with an alert; once the cancel resolves (here: it had filled), the day settles open."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _StickyCancelBroker(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(seconds=20))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=1), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "entering"
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    assert any("cancel NOT confirmed" in m for m in r.alerts)
    assert await store.has_unfinished(KEY) is True             # the worker stays
    broker.release = True
    await run_until(r, clock, PLAN.entry + timedelta(minutes=3), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,paused", [("exiting", True), ("stopped", True),
                                           ("active", False), ("scanning", False)])
async def test_s2_exiting_and_stopped_count_as_paused(status, paused):
    strat = _strat()
    await _state(KEY, status)
    assert await strat._entries_paused() is paused


@pytest.mark.asyncio
async def test_a_partial_fill_returned_by_the_paused_cancel_is_booked_and_managed():
    """The paused cancel's final state carries a partial fill (1 of 3): it is booked
    (open_qty 1) and managed, not lost."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}

    class PartialOnCancel(FakeBroker):
        async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
            o = self.orders[oid]
            self.cancels.append(oid)
            if o["opening"] and o["status"] == "new":
                o.update(status="canceled", filled_qty="1", filled_avg_price=str(o["price"]),
                         legs=[{"symbol": o["s"], "filled_avg_price": "0.46"},
                               {"symbol": o["l"], "filled_avg_price": str(round(0.46 - o["price"], 4))}])
                self.net[o["s"]] -= 1
                self.net[o["l"]] += 1
            return dict(o)
    broker = PartialOnCancel(feed, fill_open=False)
    r = make(clock, feed, broker, max_contracts=3, entry_price="natural")
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(seconds=20))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1
    assert sess["data"]["entry_order"]["filled"] == 1


@pytest.mark.asyncio
async def test_a_failed_pause_read_does_not_abort_the_entry():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")

    async def broken():
        raise RuntimeError("database is locked")
    r.entries_paused_fn = broken
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"


# --- CODE REVIEWER B2/S3 on #154 ------------------------------------------------------------
class _LostReplyBroker(FakeBroker):
    """The first opening submit LANDS (order o1 rests) but its reply is lost: unknown
    state with ref r1. order_by_ref resolves r1 (or fails, with ``lookup_fails``)."""
    lookup_fails = False

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if opening and kw.get("ref") == "r1" and getattr(self, "lost", None):
            # Alpaca dedupes a same-client_order_id resend: the runner resolves it to
            # the order that already landed (no new order).
            return {"transmitted": True, "order_id": self.lost, "ref": "r1", "resolved": True}
        out = await super().submit_spread(s, l, qty, price, opening)
        if opening and not getattr(self, "lost", None):
            self.lost, self.lost_at = out["order_id"], self.clock_now()
            return {"transmitted": False, "unknown_state": True, "ref": "r1",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return out

    def paused_after_loss(self, seconds=2):
        async def paused():
            return getattr(self, "lost", None) is not None and \
                (self.clock_now() - self.lost_at).total_seconds() >= seconds
        return paused

    async def order_by_ref(self, ref):
        if self.lookup_fails:
            return "error", None
        return ("found", dict(self.orders[self.lost])) if ref == "r1" else ("missing", None)


@pytest.mark.asyncio
async def test_b2_a_pause_during_an_unknown_state_resend_resolves_and_cancels_the_order():
    """CODE REVIEWER's probe: o1 landed (reply lost), Pause during the backoff. The gate
    resolves ref r1 and hands o1 back, so the paused path cancels it (confirmed): no
    order is left resting unmanaged; the day is skipped, nothing unfinished."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _LostReplyBroker(feed, fill_open=False)
    broker.clock_now = clock.now
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = broker.paused_after_loss(0.5)    # Pause inside the 1 s backoff
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert broker.lost in broker.cancels
    assert broker.orders[broker.lost]["status"] == "canceled"
    assert len([o for o in broker.submits if o["opening"]]) == 1        # nothing new sent
    assert sess["status"] == "skipped" and "paused" in sess["reason"]
    assert await store.has_unfinished(KEY) is False


@pytest.mark.asyncio
async def test_b2_an_unresolvable_ref_keeps_the_day_entering_until_the_ledger_resolves_it():
    """The lookup fails: the order may rest. The entry ends "cancel_unconfirmed" with an
    alert and the day stays entering (the worker stays); the next step finds o1 through
    the ledger, cancels it (confirmed) and only then settles - nothing left resting."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _LostReplyBroker(feed, fill_open=False)
    broker.lookup_fails = True
    broker.clock_now = clock.now
    r = make(clock, feed, broker, entry_price="natural")
    r.entries_paused_fn = broker.paused_after_loss(0.5)
    await run_until(r, clock, PLAN.entry + timedelta(seconds=40), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    assert any("state UNKNOWN" in m for m in r.alerts)
    # S7: while the ref can't be resolved the day is never settled (o1 may rest).
    assert sess["status"] == "entering" and await store.has_unfinished(KEY) is True
    broker.lookup_fails = False                             # Alpaca answers again
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert broker.lost in broker.cancels and broker.orders[broker.lost]["status"] == "canceled"
    assert sess["status"] == "skipped" and await store.has_unfinished(KEY) is False


@pytest.mark.asyncio
async def test_s3_an_unconfirmed_cancel_at_the_1500_deadline_keeps_the_day_entering():
    """No pause: the entry order rests unfilled to 15:00 and its cancel sticks
    (pending_cancel). Not "unfilled_by_deadline"/skipped: the day stays entering with an
    alert until the cancel resolves (here it had filled -> open)."""
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _StickyCancelBroker(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    at_1501 = datetime.combine(DAY, time(15, 1), PLAN.entry.tzinfo)
    await run_until(r, clock, at_1501, max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "entering"
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    broker.release = True
    await run_until(r, clock, at_1501 + timedelta(minutes=2), max_steps=400)
    assert (await store.get_session(KEY, DAY))["status"] == "open"


# --- CODE REVIEWER S4/S5 on #154 ------------------------------------------------------------
class _LossBroker(FakeBroker):
    """Opening submit number ``lose`` LANDS but its reply is lost (unknown state, ref
    r<lose>); the next ``then_429`` same-ref resends get a 429 (Alpaca's rate limit
    answers before its duplicate check); later same-ref resends resolve to the landed
    order (Alpaca's duplicate-client-id). ``lookup_fails`` breaks order_by_ref."""
    def __init__(self, feed, lose=1, then_429=0, **kw):
        super().__init__(feed, **kw)
        self.lose, self.then_429, self.lost, self.lookups = lose, then_429, None, 0
        self.lookup_fails, self.opening_calls = False, 0
        self.working_override = None

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        ref = kw.get("ref")
        if opening and ref and self.lost and ref == f"r{self.lose}":
            if self.then_429 > 0:
                self.then_429 -= 1
                return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
            return {"transmitted": True, "order_id": self.lost, "ref": ref, "resolved": True}
        if opening:
            self.opening_calls += 1
        out = await super().submit_spread(s, l, qty, price, opening)
        if opening and self.opening_calls == self.lose and self.lost is None:
            self.lost, self.lost_at = out["order_id"], self.clock_now()
            return {"transmitted": False, "unknown_state": True, "ref": f"r{self.lose}",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return out

    async def order_by_ref(self, ref):
        self.lookups += 1
        if self.lookup_fails:
            return "error", None
        return (("found", dict(self.orders[self.lost]))
                if self.lost and ref == f"r{self.lose}" else ("missing", None))

    def paused_after_loss(self, seconds):
        async def paused():
            return self.lost is not None and \
                (self.clock_now() - self.lost_at).total_seconds() >= seconds
        return paused


def _loss_day(lose=1, then_429=0, fill_open=False, rising=False):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _LossBroker(feed, lose=lose, then_429=then_429, fill_open=fill_open)
    broker.clock_now = clock.now
    if rising:                                  # the natural rises: a 3 s re-price replacement
        real = feed.option_quotes

        async def quotes(occs, expiry, max_age=30.0):
            if [o for o in broker.submits if o["opening"]]:
                feed.quotes[SHORT]["bid"] = round(feed.quotes[SHORT]["bid"] + 0.01, 2)
            return await real(occs, expiry, max_age)
        feed.option_quotes = quotes
    r = make(clock, feed, broker, entry_price="natural")
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_s4_a_429_on_the_same_ref_resend_never_sends_a_second_order():
    """(b) No pause: o1 landed (reply lost), the r1 resend gets a 429. The ref is kept,
    so the next try resolves o1 - a second opening order is never created."""
    clock, feed, broker, r = _loss_day(lose=1, then_429=1, fill_open=True)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    opens = [o for o in broker.submits if o["opening"]]
    assert len(opens) == 1 and opens[0]["id"] == broker.lost
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_s4_a_429_then_pause_still_resolves_and_cancels_the_landed_order():
    """(a) o1 landed, the r1 resend gets a 429, then Pause: the kept ref is resolved and
    o1 cancelled - not abandoned resting."""
    clock, feed, broker, r = _loss_day(lose=1, then_429=1)
    r.entries_paused_fn = broker.paused_after_loss(1.5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    assert broker.lookups >= 1 and broker.lost in broker.cancels
    assert broker.orders[broker.lost]["status"] == "canceled"
    assert len([o for o in broker.submits if o["opening"]]) == 1
    assert await store.has_unfinished(KEY) is False


@pytest.mark.asyncio
async def test_s5_a_lost_reply_replacement_then_pause_is_cancelled():
    """The re-price REPLACEMENT (2nd opening submit) lands with its reply lost, then
    Pause: its ref is resolved and o2 cancelled; no third order."""
    clock, feed, broker, r = _loss_day(lose=2, rising=True)
    r.entries_paused_fn = broker.paused_after_loss(0.5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    assert broker.lost is not None and broker.lost in broker.cancels
    assert broker.orders[broker.lost]["status"] == "canceled"
    assert len([o for o in broker.submits if o["opening"]]) == 2
    assert await store.has_unfinished(KEY) is False


@pytest.mark.asyncio
async def test_s5_a_replacement_lookup_error_alerts_with_the_ref_and_stays_entering():
    """The replacement's lookup fails: cancel_unconfirmed with an alert naming the ref
    (not 'None'); the ref is saved; the ledger path then cancels o2 before settling."""
    clock, feed, broker, r = _loss_day(lose=2, rising=True)
    broker.lookup_fails = True
    r.entries_paused_fn = broker.paused_after_loss(0.5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    assert sess["data"]["entry_order"]["unresolved_ref"] == "r2"
    alert = next(m for m in r.alerts if "state UNKNOWN" in m)
    assert "client ref r2" in alert and "None" not in alert
    assert sess["status"] == "entering"                    # unresolved: never settled
    broker.lookup_fails = False
    await run_until(r, clock, PLAN.entry + timedelta(minutes=4), max_steps=400)
    assert broker.lost in broker.cancels and broker.orders[broker.lost]["status"] == "canceled"


@pytest.mark.asyncio
async def test_s5_resolve_cancels_the_saved_working_order_the_ledger_missed():
    """_resolve_interrupted_entry cancel-confirms the saved entry_order.working_order_id
    even when the ledger's working-order list misses it, before settling."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=2))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)
    broker.orders["o9"] = {"id": "o9", "status": "new", "qty": 1, "price": 0.22,
                           "opening": True, "s": SHORT, "l": LONG, "filled_qty": "0", "legs": []}

    async def none_working(symbols):
        return []
    broker.working_orders = none_working
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG},
                        entry_order={"status": "cancel_unconfirmed", "working_order_id": "o9"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert "o9" in broker.cancels and broker.orders["o9"]["status"] == "canceled"


@pytest.mark.asyncio
async def test_the_final_close_alert_fires_once_while_the_cancel_stays_unconfirmed():
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _StickyCancelBroker(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, datetime.combine(DAY, time(15, 58), PLAN.entry.tzinfo),
                    max_steps=2000)
    loud = [m for m in r.alerts if "STILL unresolved" in m]
    assert (await store.get_session(KEY, DAY))["status"] == "entering" and len(loud) == 1


# --- CODE REVIEWER S6/S7/S8 on #154 ---------------------------------------------------------
@pytest.mark.asyncio
async def test_s6_h1_an_unpaused_deadline_lookup_error_keeps_the_entry_entering():
    """H1: o1 lands (reply lost), every same-ref resend gets a 429 and at the 15:00
    deadline the lookup fails. The day is NOT skipped (o1 may rest): it stays entering,
    the first send's unresolved ref r1 is saved; once Alpaca answers, recovery finds o1
    by ref, cancels it and only then settles."""
    from datetime import datetime, time
    clock, feed, broker, r = _loss_day(lose=1, then_429=10**6)
    broker.lookup_fails = True
    at_1501 = datetime.combine(DAY, time(15, 1), PLAN.entry.tzinfo)
    await run_until(r, clock, at_1501, max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "entering"
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    assert sess["data"]["entry_order"]["unresolved_ref"] == "r1"        # first-send path
    # Recovery cancels every KNOWN order first (the listing has o1), but with the ref
    # unresolved and nothing held it still never settles the day.
    assert broker.orders[broker.lost]["status"] == "canceled"
    broker.lookup_fails = False
    await run_until(r, clock, at_1501 + timedelta(minutes=2), max_steps=400)
    assert broker.lost in broker.cancels and broker.orders[broker.lost]["status"] == "canceled"
    assert (await store.get_session(KEY, DAY))["status"] == "skipped"


@pytest.mark.asyncio
async def test_s7_h4_recovery_resolves_the_saved_ref_when_the_listing_misses_it():
    """H4: entering, cancel_unconfirmed with unresolved_ref r1 and no working order id;
    the working-order listing misses o1. Recovery looks r1 up, cancels o1 (confirmed)
    and only then settles."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=2))
    feed = FakeFeed(clock, day_bars())

    class B(FakeBroker):
        async def order_by_ref(self, ref):
            return ("found", dict(self.orders["o1"])) if ref == "r1" else ("missing", None)

        async def working_orders(self, symbols):
            return []                                   # the stale listing misses o1
    broker = B(feed, fill_open=False)
    broker.orders["o1"] = {"id": "o1", "status": "new", "qty": 1, "price": 0.22,
                           "opening": True, "s": SHORT, "l": LONG, "filled_qty": "0", "legs": []}
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG},
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert "o1" in broker.cancels and broker.orders["o1"]["status"] == "canceled"
    assert (await store.get_session(KEY, DAY))["status"] == "skipped"


@pytest.mark.asyncio
async def test_s8a_an_ended_earlier_submit_clears_the_ref_and_reprices():
    """'earlier submit for ref ... ended': nothing landed, so the ref is cleared and the
    next try is a FRESH order (re-priced), not an endless dead-ref resend."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}

    class B(FakeBroker):
        refs = []

        async def submit_spread(self, s, l, qty, price, opening, **kw):
            ref = kw.get("ref")
            self.refs.append(ref)
            if opening and ref is None and len(self.refs) == 1:
                return {"transmitted": False, "unknown_state": True, "ref": "r1",
                        "detail": "Alpaca HTTP 502; order state unknown"}
            if opening and ref == "r1":
                return {"transmitted": False,
                        "detail": "earlier submit for ref r1 ended unfilled"}
            return await super().submit_spread(s, l, qty, price, opening)
    broker = B(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    assert broker.refs[:3] == [None, "r1", None]                  # then a fresh order
    assert [o for o in broker.submits if o["opening"]]
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_s8b_closes_keep_repricing_while_entries_are_paused():
    """Paused at 11:00 with the spread open; the 15:50 mid close never fills (wide
    book) and is re-priced / replaced through the 15:55 last resort, which fills at the
    takeable: entries-paused never cancels or blocks a CLOSE."""
    from tests.test_qqq_mid_rule import WIDE, _TakeableBroker
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _TakeableBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    r.entries_paused_fn = _paused_after(clock, PLAN.entry + timedelta(minutes=30))
    feed.quotes = {k: dict(v) for k, v in WIDE.items()}
    cancelled_at = []
    real_cancel = broker.cancel_confirmed

    async def cancel(oid, wait=6.0, step=0.25):
        if not broker.orders[oid]["opening"]:
            cancelled_at.append(clock.now())
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = cancel
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=2000)
    assert (await store.get_session(KEY, DAY))["status"] == "closed"
    # The 15:50 close rests until the 15:55 last resort replaces it: the pause never
    # cancels a close order on its own.
    assert cancelled_at and min(cancelled_at) >= PLAN.close_deadline


@pytest.mark.asyncio
async def test_s8c_the_manage_only_loop_never_spins():
    """Every manage-only pass takes at least 1 s of clock, however fast step() returns
    (several manage-only returns don't sleep): no busy loop."""
    clock = _YieldingClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed), entry_price="natural")
    steps = []

    async def quick_step():
        steps.append(clock.now())
        await asyncio.sleep(0)       # yields, so a spinning loop times out, never hangs

    async def always_unfinished(key):
        return True
    r.step = quick_step
    r.startup = quick_step
    r.store = type("S", (), {"has_unfinished": staticmethod(always_unfinished),
                             "get_session": store.get_session})()
    start = clock.now()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(r.run_forever(manage_only=True), timeout=0.3)
    elapsed = (clock.now() - start).total_seconds()
    assert len(steps) >= 2 and elapsed >= len(steps) - 2           # >= ~1 s of clock per pass


# --- CODE REVIEWER on 0aea3a9: H5, H3-error and the after-close nit -------------------------
@pytest.mark.asyncio
async def test_h5_a_filled_entry_with_an_unresolvable_ref_settles_open_and_is_closed():
    """H5: o1 landed AND filled (reply lost); same-ref resends 429 and the lookup fails.
    Recovery sees the ledger holding the FULL quantity - nothing more can fill - so it
    settles the day open, and the 15:50 close runs (not stuck 'entering' to an error)."""
    clock, feed, broker, r = _loss_day(lose=1, then_429=10**6)
    broker.lookup_fails = True
    real = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        out = await real(s, l, qty, price, opening, **kw)
        lost = broker.orders.get(broker.lost) if broker.lost else None
        if lost and lost["status"] == "new":                      # it filled at Alpaca
            lost.update(status="filled", filled_qty=str(lost["qty"]),
                        filled_avg_price=str(lost["price"]),
                        legs=[{"symbol": lost["s"], "filled_avg_price": "0.44"},
                              {"symbol": lost["l"], "filled_avg_price": "0.22"}])
            broker.net[lost["s"]] -= lost["qty"]
            broker.net[lost["l"]] += lost["qty"]
        return out
    broker.submit_spread = submit
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_order"]["status"] == "cancel_unconfirmed"
    assert sess["status"] == "closed"                     # settled open, then closed 15:50
    assert any(not o["opening"] for o in broker.submits)


@pytest.mark.asyncio
async def test_an_unresolved_entry_holding_nothing_at_the_close_is_skipped_quietly():
    """The ref never resolves (lookup fails all day) and nothing is held: at 16:04 the
    day ends skipped, not 'error, still open after the close'."""
    clock, feed, broker, r = _loss_day(lose=1, then_429=10**6)
    broker.lookup_fails = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "unresolved" in sess["reason"]
    assert not any("still open after the close" in m for m in r.alerts)


class _LostCloseBroker(FakeBroker):
    """The FIRST closing submit lands (rests unfilled) but its reply is lost (ref c1);
    same-ref resends 429; order_by_ref fails until ``lookup_ok``."""
    lookup_ok = False

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        ref = kw.get("ref")
        if not opening and ref == "c1":
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        out = await super().submit_spread(s, l, qty, price, opening)
        if not opening and not getattr(self, "lost_close", None) and out.get("transmitted"):
            self.lost_close = out["order_id"]
            return {"transmitted": False, "unknown_state": True, "ref": "c1",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return out

    async def order_by_ref(self, ref):
        if not self.lookup_ok:
            return "error", None
        return ("found", dict(self.orders[self.lost_close])) if ref == "c1" else ("missing", None)


@pytest.mark.asyncio
async def test_h3_error_a_lost_close_with_a_failed_lookup_is_never_doubled():
    """H3-error: the 15:50 close landed (reply lost), its resends 429 and the lookup
    fails: an UNKNOWN close, not a rejection - no second close is sent while it may
    rest; once Alpaca answers, it is cancelled (confirmed) and the close proceeds."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _LostCloseBroker(feed)
    broker.hold_closes = True
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    real_fill = broker._maybe_fill

    def no_close_fill(o):                    # the lost close rests (never fills)
        if not o["opening"] and o["id"] == getattr(broker, "lost_close", None):
            return
        return real_fill(o)
    broker._maybe_fill = no_close_fill
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=2), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    closes = [o for o in broker.submits if not o["opening"] and not o.get("rejected")]
    assert len(closes) == 1                                   # never a second close
    assert sess["data"].get("close_unresolved_ref") == "c1"
    assert any("state UNKNOWN" in m for m in r.alerts)
    broker.lookup_ok = True                                    # Alpaca answers again
    await run_until(r, clock, PLAN.close - timedelta(seconds=10), max_steps=4000)
    assert broker.lost_close in broker.cancels
    sess = await store.get_session(KEY, DAY)
    assert "close_unresolved_ref" not in sess["data"]
