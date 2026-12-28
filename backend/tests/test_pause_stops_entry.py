"""Pause stops an entry at once: from the first line of ``strategy_controls.pause`` on, no opening
order leaves the app, and its answer says what is left of the entry (engine/entry_block.py).
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio
import contextlib
import time

import aiosqlite.core
import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.broker import ledger
from app.db import base
from app.db.models import StrategyState
from app.engine import entry_block, trader_lock
from app.engine.manager import engine_manager
from app.services import strategy_controls
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from app.strategies.registry import get_strategy
from tests.qqq_alpaca_day import KEY, SHORT, Clock, StandIn, open_day
from tests.test_qqq_spread_runner import DAY
from tests.test_qqq_alpaca_recordings import _never_hangs  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]


class Events:
    """What the worker does, one event after the other: before and after each database step (every
    SQL statement and every commit), each request to Alpaca and each sleep. Counting these, not
    turns of the event loop, gives the same moments on a fast and on a slow machine.

    The day's clock also stands still while a database step runs: a slow disk must not use up the
    made-up seconds in which Pause waits for the cancel."""

    def __init__(self, m):
        self.log, self.press_at, self.press, self.pressed = [], None, None, None
        self.counting, self.running, self.test = False, 0, asyncio.current_task()
        execute, sleep, answer = aiosqlite.core.Connection._execute, Clock.sleep, StandIn.__call__

        async def db(conn, fn, *a, **k):
            step = getattr(fn, "__name__", "")
            if step not in ("execute", "commit"):
                return await self._run(execute(conn, fn, *a, **k))
            await self._event(f"before {step}")
            try:
                return await self._run(execute(conn, fn, *a, **k))
            finally:
                await self._event(f"after {step}")

        async def slept(clock, seconds):
            if seconds <= 0:
                return await sleep(clock, 0)
            await self._event("before sleep")
            while self.running:
                await sleep(clock, 0)
            await sleep(clock, seconds)
            await self._event("after sleep")

        async def request(alpaca, req):
            await self._event(f"before {req.method}")
            try:
                return await answer(alpaca, req)
            finally:
                await self._event(f"after {req.method}")
        m.setattr(aiosqlite.core.Connection, "_execute", db)
        m.setattr(Clock, "sleep", slept)
        m.setattr(StandIn, "__call__", request)

    async def _run(self, step):
        self.running += 1
        try:
            return await step
        finally:
            self.running -= 1

    async def _event(self, what):
        if not self.counting or self.pressed or asyncio.current_task() is self.test:
            return
        self.log.append(what)
        if len(self.log) - 1 == self.press_at:
            self.pressed = asyncio.get_running_loop().create_task(self.press())
            await _turn()                        # Pause's first line runs now, before the worker


_turn = lambda sleep=asyncio.sleep: sleep(0)     # one turn of the event loop, no made-up time


async def _begin(m, path, plan, qty=1):
    """The day at 10:29:59 with the real worker, wired to Pause as in the live app. The price
    falls a cent every 4 s, so a resting order is replaced again and again."""
    path.mkdir(exist_ok=True)
    ledger.reset_history_cache()
    entry_block._blocked.clear()
    entry_block._numbers.clear()
    m.setattr(trader_lock, "is_observer", lambda: False)
    events = Events(m)
    day = await open_day(m, path, plan=plan, qty=qty)
    day.events = events
    day.runner.entries_paused_fn = QqqCreditSpreadStrategy()._entries_paused
    m.setattr(QqqCreditSpreadStrategy, "build_runner", lambda self: day.runner)
    quotes = day.feed.quotes

    async def falling(occs, expiry, max_age=30):
        down = 0.01 * (day.clock.now().timestamp() // 4 % 6)
        return {o: dict(quotes[o], bid=round(0.80 - down, 2)) if o == SHORT else dict(quotes[o])
                for o in occs}
    if plan[0] == "rest":
        m.setattr(day.feed, "option_quotes", falling)
    await day.until(10, 29)
    await engine_manager.start_worker(KEY, day.runner.run_forever())
    await _to(day, lambda: day.clock.now().strftime("%H:%M:%S") >= "10:29:59")
    return day


REAL_LIMIT = 50            # seconds of real time, however many turns the machine needs in them


async def _to(day, done):
    end = time.monotonic() + REAL_LIMIT
    while not done():
        assert time.monotonic() < end, f"it never happened; the day is at {day.clock.now()}"
        await day.clock.sleep(0)


async def _booked(day):
    """Until the fill is in the app's own records."""
    end = time.monotonic() + REAL_LIMIT
    while ((await day.session()) or {}).get("status") != "open":
        assert time.monotonic() < end, await day.session()
        await day.clock.sleep(0)


def _entries(day):
    return [o for o in day.alpaca.orders.values() if o.get("order_class") == "mleg"]


async def _finish(day, minutes=5):
    end = day.clock.now().timestamp() + 60 * minutes
    await _to(day, lambda: day.clock.now().timestamp() >= end or not engine_manager.is_running(KEY))


# --- Pause at every event ---------------------------------------------------------------------
BLOCKS, BEFORE, AFTER = 25, 60, 40
CASES = [(("fill",), 1, 1), (("rest",), 1, 1), (("rest",), 3, 1), ((1, "rest"), 1, 3)]


_ways: dict[tuple, list[str]] = {}


async def _events_to_order(tmp_path, plan, order, qty) -> list[str]:
    """What the worker does from 10:29:59 until order number ``order`` reaches Alpaca (measured
    once for each case)."""
    if (plan, order, qty) in _ways:
        return _ways[plan, order, qty]
    with pytest.MonkeyPatch.context() as m:
        day = await _begin(m, tmp_path / "first", plan, qty)
        day.events.counting, log = True, day.events.log
        await _to(day, lambda: len(_entries(day)) == order)
        posts = [i for i, what in enumerate(log) if what == "before POST"]
        await engine_manager.stop_worker(KEY)
    return _ways.setdefault((plan, order, qty), log[:posts[order - 1] + 1])


@pytest.mark.parametrize("block", range(BLOCKS))
@pytest.mark.parametrize("plan, order, qty", CASES)
async def test_no_order_leaves_after_pause_at_any_event(tmp_path, plan, order, qty, block):
    """From BEFORE events before order number ``order`` goes out until AFTER events after it."""
    way = await _events_to_order(tmp_path, plan, order, qty)
    assert len(way) > 20 and {"before commit", "after commit", "before sleep"} <= set(way), way
    begin, end = max(0, len(way) - BEFORE), len(way) + AFTER
    for k in range(begin + block, end, BLOCKS):
        with pytest.MonkeyPatch.context() as m:
            await _press_at(m, tmp_path / str(k), plan, qty, k, way)


async def _press_at(m, path, plan, qty, k, way):
    passed, real, at = [], entry_block.refusal, []

    def refusal(body, **whose):      # a request past this check is on its way
        out = real(body, **whose)
        if out is None:
            passed.append(1)
        return out
    m.setattr(entry_block, "refusal", refusal)
    day = await _begin(m, path, plan, qty)
    events = day.events

    async def press():
        at.append((len(passed), day.clock.now()))
        return await strategy_controls.pause(QqqCreditSpreadStrategy())
    events.press_at, events.press, events.counting = k, press, True
    await _to(day, lambda: events.pressed and events.pressed.done())
    entry = (await events.pressed)["entry"]
    here = (k, events.log[-3:], str(at), entry)
    assert events.log[:len(way)] == way[:k + 1], here          # the same way as measured
    # A spread of an earlier day is no longer held: only the entry day can be judged below.
    on_the_way, when = at[0]
    assert (when.date(), when.hour, when.minute) in ((DAY, 10, 29), (DAY, 10, 30)), here
    await _finish(day)
    assert day.clock.now().date() == DAY, here
    assert len(passed) == on_the_way, ("an order passed the check after Pause", here)
    assert len(_entries(day)) <= on_the_way, ("an order went out after Pause", here)
    assert not [o for o in _entries(day) if o["status"] in ("new", "partially_filled")], here
    held = bool(day.alpaca._net())
    assert entry["order_may_fill"] is False and bool(entry["held"]) == held, here
    assert (entry["order"] == "cancelled") == (
        not held and "canceled" in [o["status"] for o in _entries(day)]), here
    s = await day.session()
    if held:
        assert s["status"] == "open", here
    elif s:
        assert s["status"] in ("pending", "skipped"), here   # pending: nothing had begun
        assert "reject" not in s["reason"], s["reason"]      # paused is no refusal by Alpaca
        assert not [x for x in day.alerts if "refused" in x], day.alerts
    await engine_manager.stop_worker(KEY)


# --- what Pause answers -----------------------------------------------------------------------
async def test_a_slow_cancel_is_said(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    await _to(day, lambda: _entries(day))
    day.alpaca.slow_cancels = 10_000
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    ids = [o["id"] for o in _entries(day)][-1:]
    text = (f"An entry order may still fill ({ids[0]}). Check Alpaca. The app can't tell yet whether "
            f"a spread is held.")
    assert out["entry"] == {"order": "may_fill", "order_ids": ids, "order_may_fill": True,
                            "held": None, "text": text}
    assert [a for a in day.alerts if a.endswith("paused: " + text)]
    await engine_manager.stop_worker(KEY)


async def test_a_held_spread_is_said(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    await _to(day, lambda: _entries(day))
    await _booked(day)
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert out["entry"] == {"order": "none", "order_ids": [], "order_may_fill": False, "held": 1,
                            "text": "No entry order is working. 1 spread is held; pausing "
                                    "doesn't close it."}
    await engine_manager.stop_worker(KEY)


async def test_a_spread_the_app_does_not_know_yet_is_never_denied(monkeypatch, tmp_path):
    """The first order filled, its reply was lost, and Alpaca can't be reached since."""
    day = await _begin(monkeypatch, tmp_path, ("lost",))
    answer = day.alpaca._answer

    def gone(req):
        if _entries(day):
            raise httpx.ConnectError("Alpaca can't be reached", request=req)
        return answer(req)
    monkeypatch.setattr(day.alpaca, "_answer", gone)
    await _to(day, lambda: _entries(day))
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert day.alpaca._net()                                         # it is held
    assert out["entry"]["held"] is None and out["entry"]["order_may_fill"] is True
    assert "No spread" not in out["entry"]["text"] and "can't tell yet" in out["entry"]["text"]
    await engine_manager.stop_worker(KEY)


async def test_a_spread_held_to_expiry_is_said_after_the_close(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    await engine_manager.stop_worker(KEY)
    await day.until(16, 6)
    day.clock.t = day.start.replace(hour=16, minute=6)       # the worker slept on to the next day
    assert (await day.session())["status"] == "expiry_pending"
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert out["entry"]["held"] == 1 and "1 spread is held" in out["entry"]["text"]


@pytest.mark.parametrize("status, data, held", [
    (None, {}, 0), ("pending", {}, 0), ("skipped", {}, 0), ("missed", {}, 0), ("closed", {}, 0),
    ("settled", {}, 0), ("open", {"open_qty": 2}, 2), ("expiry_pending", {"open_qty": 2}, 2),
    ("entering", {}, None), ("error", {"open_qty": 1}, None), ("shares_open", {}, None),
    ("open", {"open_qty": 1, "unsettled": [{"id": "a"}]}, None),
    ("skipped", {"unsettled": [{"ref": "r"}]}, None), ("something new", {}, None)])
async def test_held_is_a_number_only_when_it_is_known(monkeypatch, status, data, held):
    from app.strategies.qqq_credit_spread import store

    async def row(key, day):
        return None if status is None else {"status": status, "data": data}
    monkeypatch.setattr(store, "get_session", row)
    assert (await QqqCreditSpreadStrategy().entry_state())["held"] == held


async def test_an_unreadable_state_is_said(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))

    async def fails(self):
        raise OSError("disk full")
    monkeypatch.setattr(QqqCreditSpreadStrategy, "entry_state", fails)
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert out["entry"]["order_may_fill"] is None and "can't tell" in out["entry"]["text"]
    assert not _entries(day)


# --- the block --------------------------------------------------------------------------------
async def test_a_resend_after_a_lost_reply_is_held_and_the_first_order_found(monkeypatch, tmp_path):
    """The reply to the first order is lost. Pause comes before the resend: nothing is sent again,
    and the order that did land is found and cancelled."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    post, lost = day.alpaca._post, []

    def lose_first(req):
        out = post(req)
        if not lost:
            lost.append(1)
            entry_block.block(KEY)
            raise httpx.ReadTimeout("the reply never came", request=req)
        return out
    monkeypatch.setattr(day.alpaca, "_post", lose_first)
    await _to(day, lambda: lost)
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    await _finish(day)
    assert [o["status"] for o in _entries(day)] == ["canceled"]
    assert out["entry"]["order_may_fill"] is False


async def test_a_pause_that_cannot_be_saved_still_holds_the_entry(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))

    def fails():
        raise OSError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(strategy_controls, "session_scope", fails)
        with pytest.raises(strategy_controls.PauseNotSaved, match="don't restart the app"):
            await strategy_controls.pause(QqqCreditSpreadStrategy())
    await _finish(day, 60)
    assert not _entries(day)
    assert await _saved() == "scanning"


async def test_a_pause_that_cannot_be_saved_still_cancels_a_resting_order(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    await _to(day, lambda: _entries(day))
    now = await day.feed.option_quotes(list(day.feed.quotes), None)

    async def steady(occs, expiry, max_age=30):          # no re-price: the order just rests
        return {o: dict(now[o]) for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", steady)
    await _to(day, lambda: len(_entries(day)) == 2)      # the first cent is given up after 3 s
    since = day.clock.now().timestamp()
    await _to(day, lambda: day.clock.now().timestamp() >= since + 20)

    def fails():
        raise OSError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(strategy_controls, "session_scope", fails)
        with pytest.raises(strategy_controls.PauseNotSaved, match="don't restart the app"):
            await strategy_controls.pause(QqqCreditSpreadStrategy())
    at = day.clock.now().timestamp()
    await _to(day, lambda: _entries(day)[-1]["status"] == "canceled")
    assert day.clock.now().timestamp() - at <= 3
    await _finish(day)
    assert len(_entries(day)) == 2 and (await day.session())["status"] == "skipped"


LEGS = lambda *hows: {"legs": [{"position_intent": how} for how in hows]}
OPENS = [LEGS("sell_to_open", "buy_to_open"), LEGS("sell_to_open", "buy_to_close"),
         {"position_intent": "buy_to_open"}]
CLOSES = [LEGS("buy_to_close", "sell_to_close"),                               # a close, an unwind
          {"type": "stop", "position_intent": "buy_to_close"},                 # a protective stop
          {"type": "market", "position_intent": "sell_to_close"}]


async def test_only_opening_orders_of_the_paused_strategy_are_held():
    for body in OPENS + CLOSES:
        assert entry_block.refusal(body, strategy=KEY) is None                 # nothing is paused
        assert entry_block.refusal(body) is None
    entry_block.block(KEY)
    for body in OPENS:
        assert entry_block.refusal(body, strategy=KEY)
        assert entry_block.refusal(body)                   # names no strategy: held while any is
        assert entry_block.refusal(body, strategy="xsp_iron_fly") is None
        assert entry_block.refusal(body, strategy=KEY + "_two") is None
    for body in CLOSES:
        assert entry_block.refusal(body, strategy=KEY) is None and entry_block.refusal(body) is None
    shares = {"symbol": "QQQ", "side": "sell", "type": "market"}               # says no intent
    assert entry_block.refusal(shares) and entry_block.refusal(shares, closing=True) is None
    entry_block.lift(KEY)
    for body in OPENS:
        assert entry_block.refusal(body, strategy=KEY) is None


async def test_an_order_prepared_before_a_pause_never_goes_out_after_a_start(monkeypatch, tmp_path):
    """Pause and Start both land while the first order is being prepared."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    new_ref, seen = day.runner.broker.new_ref, []

    async def pressed(opening, qty):
        ref = await new_ref(opening, qty)
        entry_block.block(KEY)
        entry_block.lift(KEY)
        seen.append(ref)
        return ref
    monkeypatch.setattr(day.runner.broker, "new_ref", pressed)
    await _finish(day, 60)
    assert len(seen) == 1 and not _entries(day)
    s = await day.session()
    assert s["status"] == "skipped" and "paused" in s["reason"]


async def test_the_shares_and_other_closes_say_so_to_the_send_function(monkeypatch):
    """Every order without an intent says whether it closes; every option order names its strategy."""
    from app.broker import orders
    from app.engine import kill_share_close
    import inspect
    import re
    source = inspect.getsource(orders) + inspect.getsource(kill_share_close)
    calls = re.findall(r"await (?:orders\.)?_transmit\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)", source)
    assert len(calls) == 6
    assert sum("closing=" in c for c in calls) == 4 and sum("strategy=" in c for c in calls) == 1
    assert [c for c in calls if "closing=" not in c and "strategy=" not in c][0].count("bracket") == 1


# --- a Pause that can't be read ---------------------------------------------------------------
def _unreadable(day, m, seconds):
    """The saved status can't be read for ``seconds`` from now on."""
    until, real, asked = day.clock.now().timestamp() + seconds, day.runner.entries_paused_fn, []

    async def read():
        if day.clock.now().timestamp() < until:
            asked.append(1)
            raise OSError("database is locked")
        return await real()
    m.setattr(day.runner, "entries_paused_fn", read)
    return asked


@pytest.mark.parametrize("seconds, alerts", [(60, 1), (1500, 1)])
async def test_the_database_fails_at_1030_then_one_entry_goes_out(monkeypatch, tmp_path, seconds, alerts):
    """25 minutes is longer than a late start may be: the wait is saved, so the day still trades."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    begin, asked = day.clock.now().timestamp(), _unreadable(day, monkeypatch, seconds)
    await _to(day, lambda: _entries(day))
    assert asked and day.clock.now().timestamp() - begin >= seconds
    await _booked(day)
    later = day.clock.now().timestamp() + 60                 # and no second one after it
    await _to(day, lambda: day.clock.now().timestamp() >= later or not engine_manager.is_running(KEY))
    assert len(_entries(day)) == 1 and (await day.session())["status"] == "open"
    assert len([a for a in day.alerts if "can't say whether QQQ is paused" in a]) == alerts
    await engine_manager.stop_worker(KEY)


async def test_a_resting_order_stays_while_pause_cannot_be_read(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    await _to(day, lambda: len(_entries(day)) == 2)
    _unreadable(day, monkeypatch, 60)
    end = day.clock.now().timestamp() + 55
    await _to(day, lambda: day.clock.now().timestamp() >= end)
    assert len(_entries(day)) == 2 and _entries(day)[-1]["status"] == "new"    # not re-priced
    await _to(day, lambda: len(_entries(day)) == 3)                            # then it goes on
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert out["entry"]["order"] == "cancelled"
    await engine_manager.stop_worker(KEY)


async def test_never_readable_ends_at_the_last_entry_time(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    _unreadable(day, monkeypatch, 6 * 3600)
    await _to(day, lambda: day.clock.now().strftime("%H:%M") >= "15:01")
    s = await day.session()
    assert not _entries(day) and s["status"] == "skipped" and "Pause can't be read" in s["reason"]
    await engine_manager.stop_worker(KEY)


async def test_a_pause_saved_by_another_process_is_seen(monkeypatch, tmp_path):
    """Pressed in an observer: only the database tells this one."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    await _to(day, lambda: len(_entries(day)) == 2)
    async with base.session_scope() as db:
        (await db.get(StrategyState, KEY)).status = "exiting"
    await _finish(day)
    assert [o["status"] for o in _entries(day)] == ["canceled", "canceled"]


async def test_a_429_is_not_resent_after_pause(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    refused = []

    def busy(req):
        refused.append(1)
        return httpx.Response(429, json={"message": "too many requests"})
    monkeypatch.setattr(day.alpaca, "_post", busy)
    await _to(day, lambda: refused)
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    await _finish(day)
    assert len(refused) == 1 and out["entry"]["order_may_fill"] is False


async def test_a_day_waiting_for_quotes_ends_with_pause(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))

    async def none(occs, expiry, max_age=30):
        return {}
    quotes = day.feed.option_quotes
    monkeypatch.setattr(day.feed, "option_quotes", none)
    await _to(day, lambda: day.clock.now().strftime("%H:%M:%S") >= "10:32:00")
    await strategy_controls.pause(QqqCreditSpreadStrategy())
    await strategy_controls.pause(QqqCreditSpreadStrategy())                   # pressed twice
    monkeypatch.setattr(day.feed, "option_quotes", quotes)
    await _finish(day)
    assert not _entries(day) and (await day.session())["status"] == "skipped"


# --- Start ------------------------------------------------------------------------------------
@pytest_asyncio.fixture
async def routes(monkeypatch):
    """The real Start route; ``started`` notes whether the block was still there at each start."""
    from app.routers import strategies
    started, running = [], []

    async def start(key, coro):
        coro.close()
        started.append(entry_block.blocked(key))
    monkeypatch.setattr(strategies.engine_manager, "start_worker", start)
    monkeypatch.setattr(strategies.engine_manager, "is_running", lambda key: bool(running))
    # On the registered strategy itself: another test may have left one of its own there.
    monkeypatch.setattr(get_strategy(KEY), "activation_block_reason", lambda: None)
    monkeypatch.setattr(trader_lock, "observer_reason", lambda: None)
    await base.init_db()
    await _save("stopped")
    strategies.started, strategies.running = started, running
    yield strategies
    del strategies.started, strategies.running


async def _save(status):
    async with base.session_scope() as db:
        await db.merge(StrategyState(key=KEY, name="QQQ", ready=True, status=status))


async def _saved():
    async with base.session_scope() as db:
        return (await db.get(StrategyState, KEY)).status


def _unfinished(monkeypatch, value):
    async def has(self):
        return value
    monkeypatch.setattr(QqqCreditSpreadStrategy, "has_unfinished_session", has)


async def test_start_lifts_the_block(routes):
    entry_block.block(KEY)
    await routes.activate(KEY)
    assert routes.started == [False] and await _saved() == "scanning"


@pytest.mark.parametrize("unfinished", [False, True])
async def test_start_after_a_pause_that_was_not_saved(monkeypatch, routes, unfinished):
    """The old worker runs on. It finishes a day in flight; otherwise a new one takes its place,
    as the old one never enters again."""
    await _save("scanning")
    routes.running.append(1)
    _unfinished(monkeypatch, unfinished)
    entry_block.block(KEY)
    if unfinished:
        with pytest.raises(HTTPException) as err:
            await routes.activate(KEY)
        assert err.value.status_code == 409 and entry_block.blocked(KEY) and not routes.started
    else:
        await routes.activate(KEY)
        assert routes.started == [False]


async def test_a_start_that_cannot_be_saved_lifts_nothing(monkeypatch, routes):
    entry_block.block(KEY)

    async def state(key):
        return None
    monkeypatch.setattr(routes, "_state", state)

    def fails():
        raise OSError("disk full")
    monkeypatch.setattr(routes, "session_scope", fails)
    with pytest.raises(OSError):
        await routes.activate(KEY)
    assert entry_block.blocked(KEY) and not routes.started


async def test_start_waits_until_pause_has_finished(monkeypatch, routes):
    going, go_on = asyncio.Event(), asyncio.Event()

    async def slow(strat):
        going.set()
        await go_on.wait()
        return {"key": KEY, "status": "stopped"}
    monkeypatch.setattr(strategy_controls, "_pause", slow)
    pausing = asyncio.create_task(strategy_controls.pause(QqqCreditSpreadStrategy()))
    await going.wait()
    with pytest.raises(HTTPException) as err:
        await routes.activate(KEY)
    assert err.value.status_code == 409 and entry_block.blocked(KEY) and not routes.started
    go_on.set()
    await pausing
    assert entry_block.blocked(KEY)
    await routes.activate(KEY)
    assert routes.started == [False]


async def test_a_pause_pressed_while_start_saves_wins(monkeypatch, routes):
    _unfinished(monkeypatch, False)
    real, pausing = routes.session_scope, []

    @contextlib.asynccontextmanager
    async def scope():
        async with real() as db:
            yield db
        if not pausing:
            pausing.append(asyncio.create_task(strategy_controls.pause(QqqCreditSpreadStrategy())))
            await asyncio.sleep(0)                      # pressed: its block is there
    async def stopped(status=None):
        return None
    monkeypatch.setattr(routes, "_state", stopped)
    monkeypatch.setattr(routes, "session_scope", scope)
    with pytest.raises(HTTPException) as err:
        await routes.activate(KEY)
    assert "Pause was pressed" in err.value.detail
    await pausing[0]
    assert entry_block.blocked(KEY) and not routes.started and await _saved() == "stopped"
