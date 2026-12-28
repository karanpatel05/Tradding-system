"""Pause stops an entry at once: from the first line of ``strategy_controls.pause`` on, no opening
order leaves the app, and its answer says what is left of the entry (engine/entry_block.py).
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio

import httpx
import pytest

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


async def _begin(m, path, plan):
    """The day at 10:29:59 with the real worker, wired to Pause as in the live app. The price
    falls a cent every 4 s, so a resting order is replaced again and again."""
    path.mkdir(exist_ok=True)
    ledger.reset_history_cache()
    entry_block._blocked.clear()
    m.setattr(trader_lock, "is_observer", lambda: False)
    day = await open_day(m, path, plan=plan)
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


def _entries(day):
    return [o for o in day.alpaca.orders.values() if o.get("order_class") == "mleg"]


async def _finish(day, minutes=5):
    end = day.clock.now().timestamp() + 60 * minutes
    await _to(day, lambda: day.clock.now().timestamp() >= end or not engine_manager.is_running(KEY))


# --- Pause at every step ----------------------------------------------------------------------
@pytest.mark.parametrize("block", range(5))
@pytest.mark.parametrize("plan, after_orders", [(("fill",), 0), (("rest",), 0), (("rest",), 2)])
async def test_no_order_leaves_after_pause_at_any_step(tmp_path, plan, after_orders, block):
    """100 steps before the first order goes out to 50 after it. ``after_orders``: 150 steps from
    there (2: while the third try is being made)."""
    first = 0 if after_orders else await _steps_to_the_first_order(tmp_path, plan) - 100
    for k in range(first + block * 30, first + block * 30 + 30):
        with pytest.MonkeyPatch.context() as m:
            passed, real = [], entry_block.refusal

            def refusal(ref, body):          # a request past this check is on its way
                out = real(ref, body)
                if out is None:
                    passed.append(ref)
                return out
            m.setattr(entry_block, "refusal", refusal)
            day = await _begin(m, tmp_path / str(k), plan)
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
            s = await day.session()
            if held:
                assert s["status"] == "open"
            elif s:
                assert s["status"] in ("pending", "skipped")     # pending: nothing had begun
                assert "reject" not in s["reason"], s["reason"]  # paused is no refusal by Alpaca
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
    assert out["entry"] == {"order_may_fill": True, "held": 0,
                            "text": "An entry order may still fill. Check Alpaca."}
    await engine_manager.stop_worker(KEY)


async def test_a_held_spread_is_said(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    await _to(day, lambda: _entries(day))
    for _ in range(200):
        await day.clock.sleep(0)
    out = await strategy_controls.pause(QqqCreditSpreadStrategy())
    assert out["entry"] == {"order_may_fill": False, "held": 1, "text":
                            "No entry order is working. 1 spread is held; pausing doesn't close it."}
    await engine_manager.stop_worker(KEY)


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
        with pytest.raises(OSError):
            await strategy_controls.pause(QqqCreditSpreadStrategy())
    await _finish(day, 60)
    assert not _entries(day)
    async with base.session_scope() as db:
        assert (await db.get(StrategyState, KEY)).status == "scanning"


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
        with pytest.raises(OSError):
            await strategy_controls.pause(QqqCreditSpreadStrategy())
    at = day.clock.now().timestamp()
    await _to(day, lambda: _entries(day)[-1]["status"] == "canceled")
    assert day.clock.now().timestamp() - at <= 3
    await _finish(day)
    assert len(_entries(day)) == 2 and (await day.session())["status"] == "skipped"


async def test_only_opening_orders_of_the_paused_strategy_are_held():
    legs = lambda how: {"legs": [{"position_intent": f"sell_to_{how}"},
                                 {"position_intent": f"buy_to_{how}"}]}
    ref = f"{KEY}-QQQ-1a2b3c4d"
    assert entry_block.refusal(ref, legs("open")) is None
    entry_block.block(KEY)
    assert entry_block.refusal(ref, legs("open"))
    assert entry_block.refusal(ref, {"position_intent": "sell_to_open"})
    assert entry_block.refusal(ref, legs("close")) is None
    assert entry_block.refusal(ref, {"side": "sell", "symbol": "QQQ"}) is None
    assert entry_block.refusal("xsp_iron_fly-XSP-1a2b3c4d", legs("open")) is None
    assert entry_block.refusal(f"{KEY}_two-QQQ-1a2b3c4d", legs("open")) is None
    assert entry_block.refusal("-QQQ-1a2b3c4d", legs("close")) is None
    entry_block.lift(KEY)
    assert entry_block.refusal(ref, legs("open")) is None


@pytest.mark.parametrize("unfinished", [False, True])
async def test_start_lifts_the_block_but_not_while_a_day_is_being_finished(monkeypatch, unfinished):
    from fastapi import HTTPException

    from app.routers import strategies as routes
    started = []

    async def start(key, coro):
        coro.close()
        started.append(entry_block.blocked(key))

    async def has(self):
        return unfinished
    monkeypatch.setattr(routes.engine_manager, "start_worker", start)
    monkeypatch.setattr(routes.engine_manager, "is_running", lambda key: unfinished)
    monkeypatch.setattr(QqqCreditSpreadStrategy, "has_unfinished_session", has)
    monkeypatch.setattr(QqqCreditSpreadStrategy, "activation_block_reason", lambda self: None)
    monkeypatch.setattr(trader_lock, "observer_reason", lambda: None)
    await base.init_db()
    async with base.session_scope() as db:
        await db.merge(StrategyState(key=KEY, name="QQQ", ready=True,
                                     status="scanning" if unfinished else "stopped"))
    entry_block.block(KEY)
    if unfinished:                     # its worker still finishes the day of an unsaved pause
        with pytest.raises(HTTPException) as err:
            await routes.activate(KEY)
        assert err.value.status_code == 409 and entry_block.blocked(KEY) and not started
    else:
        await routes.activate(KEY)
        assert started == [False]
