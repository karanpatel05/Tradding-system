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
