"""Pause stops an entry at once: from the first line of ``strategy_controls.pause`` on, no opening
order leaves the app, and its answer says what is left of the entry (engine/entry_block.py).
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio
import contextlib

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
from tests.qqq_alpaca_day import KEY, SHORT, open_day
from tests.test_qqq_alpaca_recordings import _never_hangs  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]


async def _begin(m, path, plan, qty=1):
    """The day at 10:29:59 with the real worker, wired to Pause as in the live app. The price
    falls a cent every 4 s, so a resting order is replaced again and again."""
    path.mkdir(exist_ok=True)
    ledger.reset_history_cache()
    entry_block._blocked.clear()
    entry_block._numbers.clear()
    m.setattr(trader_lock, "is_observer", lambda: False)
    day = await open_day(m, path, plan=plan, qty=qty)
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


async def _to(day, done, steps=300_000):
    for _ in range(steps):
        if done():
            return
        await day.clock.sleep(0)
    raise AssertionError("it never happened")


async def _booked(day):
    """Until the fill is in the app's own records, however many steps this machine needs."""
    for _ in range(300_000):
        if ((await day.session()) or {}).get("status") == "open":
            return
        await day.clock.sleep(0)
    raise AssertionError((await day.session())["status"])


def _entries(day):
    return [o for o in day.alpaca.orders.values() if o.get("order_class") == "mleg"]


async def _finish(day, minutes=5):
    end = day.clock.now().timestamp() + 60 * minutes
    await _to(day, lambda: day.clock.now().timestamp() >= end or not engine_manager.is_running(KEY))


# --- Pause at every step ----------------------------------------------------------------------
@pytest.mark.parametrize("block", range(10))
@pytest.mark.parametrize("plan, after_orders, qty", [
    (("fill",), 0, 1), (("rest",), 0, 1), (("rest",), 2, 1), ((1, "rest"), 0, 3)])
async def test_no_order_leaves_after_pause_at_any_step(tmp_path, plan, after_orders, qty, block):
    """100 steps before the first order goes out to 50 after it. ``after_orders``: 150 steps from
    there (2: while the third try is being made)."""
    first = 0 if after_orders else await _steps_to_the_first_order(tmp_path, plan) - 100
    for k in range(first + block * 15, first + block * 15 + 15):
        with pytest.MonkeyPatch.context() as m:
            passed, real = [], entry_block.refusal

            def refusal(body, **whose):      # a request past this check is on its way
                out = real(body, **whose)
                if out is None:
                    passed.append(1)
                return out
            m.setattr(entry_block, "refusal", refusal)
            day = await _begin(m, tmp_path / str(k), plan, qty)
            if after_orders:
                await _to(day, lambda: len(_entries(day)) == after_orders)
            for _ in range(k):
                await day.clock.sleep(0)
            on_the_way = len(passed)
            out = await strategy_controls.pause(QqqCreditSpreadStrategy())
            entry = out["entry"]
            await _finish(day)
            assert len(passed) == on_the_way, "an order passed the check after Pause"
            assert len(_entries(day)) <= on_the_way, "an order went out after Pause"
            working = [o for o in _entries(day) if o["status"] in ("new", "partially_filled")]
            assert not working
            held = bool(day.alpaca._net())
            assert entry["order_may_fill"] is False and bool(entry["held"]) == held, (k, entry)
            assert (entry["order"] == "cancelled") == (
                not held and "canceled" in [o["status"] for o in _entries(day)]), (k, entry)
            s = await day.session()
            if held:
                assert s["status"] == "open"
            elif s:
                assert s["status"] in ("pending", "skipped")     # pending: nothing had begun
                assert "reject" not in s["reason"], s["reason"]  # paused is no refusal by Alpaca
                assert not [x for x in day.alerts if "refused" in x], day.alerts
            await engine_manager.stop_worker(KEY)


async def _steps_to_the_first_order(tmp_path, plan) -> int:
    with pytest.MonkeyPatch.context() as m:
        day, n = await _begin(m, tmp_path / "first", plan), 0
        while not _entries(day):
            await day.clock.sleep(0)
            n += 1
        await engine_manager.stop_worker(KEY)
    assert n > 100
    return n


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
    await _to(day, lambda: _entries(day), 3_000_000)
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
    await _to(day, lambda: day.clock.now().strftime("%H:%M") >= "15:01", 6_000_000)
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
    monkeypatch.setattr(QqqCreditSpreadStrategy, "activation_block_reason", lambda self: None)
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
