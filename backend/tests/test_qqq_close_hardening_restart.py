"""PR B (docs/qqq-close-hardening-table.md), hold_to_expiry OFF: a hard restart while the
15:50 close rests (M10: the new worker adopts it - never a second close, never two live
ones, even with a lagging listing), H19 with the setting off (an after-close check failing
past midnight is retried next morning) and H20's D03 pin. Built from the 12-22 survey."""
import asyncio
from datetime import timedelta

import httpx
import pytest

from app.strategies.qqq_credit_spread.runner import ERROR_BACKOFF
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)
from tests.test_qqq_recovery_table import _U


def _closes(broker):
    return [o for o in broker.submits if not o["opening"]]


def _live_closes(broker):
    return [o for o in broker.orders.values() if not o["opening"] and o["status"] == "new"]


async def _open_day(broker_cls=FakeBroker, **bk):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = broker_cls(feed, **bk)
    r = make(clock, feed, broker)                      # hold_to_expiry=False (default)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    return clock, feed, broker, r



async def _hard_restart_with_resting_close():
    """r1 sends the 15:50 close (it rests) and the process dies (no cancel runs)."""
    clock, feed, broker, r1 = await _open_day()
    feed.quotes[SHORT]["mid"] = 0.60                         # the close rests
    submitted = asyncio.Event()
    broker.on_submit = lambda n: submitted.set()
    real_sleep, real_cancel = clock.sleep, broker.cancel_confirmed

    async def slow_sleep(seconds):
        await real_sleep(seconds)
        await asyncio.sleep(0.005)
    clock.sleep = slow_sleep

    async def dead_cancel(oid, wait=6.0, step=0.25):         # SIGKILL: nothing is cancelled
        return dict(broker.orders[oid])
    broker.cancel_confirmed = dead_cancel
    clock.t = PLAN.final_close
    task = asyncio.create_task(r1.step())
    await asyncio.wait_for(submitted.wait(), 10)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    clock.sleep, broker.cancel_confirmed, broker.on_submit = real_sleep, real_cancel, None
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closing"
    assert not sess["data"].get("closes") and not sess["data"].get("final_close")
    assert len(_live_closes(broker)) == 1
    return clock, feed, broker


@pytest.mark.asyncio
async def test_m10_restart_no_second_close_before_1555():
    """M10-restart: a new runner on the same DB while the 15:50 close rests before 15:55
    must not send a second close (and never two live closes)."""
    clock, feed, broker = await _hard_restart_with_resting_close()
    first = _live_closes(broker)[0]["id"]
    n0 = len(_closes(broker))
    peak = {"n": 0}
    broker.on_submit = lambda n: peak.__setitem__("n", max(peak["n"], len(_live_closes(broker))))
    clock.t += timedelta(minutes=1)                          # 15:51: the new process
    r2 = make(clock, feed, broker)
    await run_until(r2, clock, PLAN.close_deadline - timedelta(seconds=2), max_steps=6000)
    seq = [(o["id"], o["status"]) for o in broker.orders.values() if not o["opening"]]
    assert peak["n"] <= 1, seq                               # I4: never two live closes
    assert len(_closes(broker)) == n0, (f"second close sent after restart; "
                                        f"first={first} cancels={broker.cancels} seq={seq}")


@pytest.mark.asyncio
async def test_m10_restart_with_a_lagging_listing_never_two_live_closes():
    """M10-restart, the listing lags (the resting close isn't listed yet to the new
    process): it must still never have two live closes (I4)."""
    clock, feed, broker = await _hard_restart_with_resting_close()
    real_list = broker.working_orders

    async def lag(symbols):
        if clock.now() < PLAN.close_deadline:
            return []
        return await real_list(symbols)
    broker.working_orders = lag
    peak = {"n": 0}
    broker.on_submit = lambda n: peak.__setitem__("n", max(peak["n"], len(_live_closes(broker))))
    clock.t += timedelta(minutes=1)
    r2 = make(clock, feed, broker)
    await run_until(r2, clock, PLAN.close_deadline - timedelta(seconds=2), max_steps=6000)
    seq = [(o["id"], o["status"]) for o in broker.orders.values() if not o["opening"]]
    assert peak["n"] <= 1, seq
    first = [o for o in broker.submits if not o["opening"]][0]["id"]
    assert first not in broker.cancels, seq          # adopted, not churned before 15:55


@pytest.mark.asyncio
async def test_m10_a_close_re_attempt_with_a_lagging_listing_cancels_the_known_one_first():
    """_close with the listing lagging and the adopted close resting in close_unsettled:
    that close is cancel-confirmed BEFORE any new close (never two live)."""
    clock, feed, broker = await _hard_restart_with_resting_close()
    first = _live_closes(broker)[0]["id"]

    async def lag(symbols):
        return []
    clock.t += timedelta(minutes=1)
    r2 = make(clock, feed, broker)
    await r2.step()                                  # adopts it
    broker.working_orders = lag
    peak = {"n": 0}
    broker.on_submit = lambda n: peak.__setitem__("n", max(peak["n"], len(_live_closes(broker))))
    sess = await store.get_session(KEY, DAY)
    await r2._close(PLAN, sess, deadline=clock.now() + timedelta(seconds=20),
                    cancel_at_deadline=False)
    assert peak["n"] <= 1
    assert first in broker.cancels


# ---------------------------------------------------------------- H19 -----------------
async def _entering_after_close(broker, clock, *, unsettled):
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        quantity=1, limit_credit=0.22, unsettled=unsettled)
    await store.save(sess)


def _down_until(broker, clock, until, name="working_orders"):
    real = getattr(broker, name)

    async def down(*a, **kw):
        if clock.now() < until:
            raise httpx.ConnectTimeout("Alpaca connect timed out")
        return await real(*a, **kw)
    setattr(broker, name, down)


async def _forever(r, clock, until, max_steps=6000):
    """run_forever's loop (startup retried, step errors backed off) with a step cap."""
    started = False
    for _ in range(max_steps):
        if clock.now() >= until:
            return
        try:
            if not started:
                await r.startup()
                started = True
            await r.step()
        except Exception:  # noqa: BLE001
            await clock.sleep(ERROR_BACKOFF)
    raise AssertionError("did not reach the target time")


@pytest.mark.asyncio
async def test_h19_hold_off_the_running_worker_settles_it_next_morning():
    clock = FakeClock(PLAN.close + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    await _entering_after_close(broker, clock, unsettled=[])
    r = make(clock, feed, broker)                           # hold OFF
    _down_until(broker, clock, PLAN.close + timedelta(hours=9))     # ~01:00 ET
    r._stale_checked = DAY
    for _ in range(4000):
        if clock.now() >= PLAN.entry + timedelta(days=1):
            break
        await r.step()
    assert (await store.get_session(KEY, DAY))["status"] == "skipped"


@pytest.mark.asyncio
async def test_h19_hold_off_a_fresh_worker_next_morning_with_reads_still_failing():
    """A new process starts next morning 08:00 while Alpaca still fails until 09:00:
    startup's stale check must be retried (by startup or step), never stuck entering."""
    clock = FakeClock(PLAN.open + timedelta(days=1) - timedelta(minutes=90))   # 08:00 next day
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    await _entering_after_close(broker, clock, unsettled=[])
    r = make(clock, feed, broker)
    _down_until(broker, clock, PLAN.open + timedelta(days=1) - timedelta(minutes=30))
    await _forever(r, clock, PLAN.open + timedelta(days=1) + timedelta(minutes=30))
    assert (await store.get_session(KEY, DAY))["status"] == "skipped"


@pytest.mark.asyncio
async def test_h19_hold_off_U_nonempty_ref_lookup_fails_past_midnight():
    """R9b through midnight: an entry ref in U whose lookup errors until ~01:00, then reads
    missing (no fill): the running worker settles it the next morning as skipped, never
    left entering (and never skipped while the lookups still error)."""
    clock = FakeClock(PLAN.close + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    await _entering_after_close(broker, clock, unsettled=[{"ref": "r1", "side": "entry",
                                                           "state": "unknown"}])
    r = make(clock, feed, broker)
    r._stale_checked = DAY
    mid_night = PLAN.close + timedelta(hours=9)
    statuses = []
    for _ in range(6000):
        if clock.now() >= PLAN.entry + timedelta(days=1):
            break
        if clock.now() >= mid_night:
            broker.lookup = "missing"
        await r.step()
        if clock.now() < mid_night:
            statuses.append((await store.get_session(KEY, DAY))["status"])
    assert "skipped" not in statuses                       # never skipped while erroring
    final = await store.get_session(KEY, DAY)
    print("H19c FINAL", final["status"], final.get("reason"), r.alerts)
    assert final["status"] in ("skipped", "error")
    assert (await store.get_session(KEY, DAY))["status"] != "entering"


@pytest.mark.asyncio
async def test_h20_d03_the_dropped_block_is_saved_on_its_own():
    """D03 alone (CODE REVIEWER): the dropped block naming a settled entry order is SAVED
    by the step itself - not only because the close that follows saves the row."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    oid = sess["data"]["entry_order"]["order_ids"][0]
    sess["data"]["close_blocked"] = {"id": oid}
    await store.save(sess)

    async def no_close(plan, sess):
        return None
    r.do_final_close = no_close                      # nothing else saves the row
    clock.t = PLAN.final_close
    await r.step()
    assert "close_blocked" not in (await store.get_session(KEY, DAY))["data"]


@pytest.mark.asyncio
async def test_m10_the_adopted_close_is_the_one_the_last_resort_replaces():
    """After the restart's adopt, the 15:55 last resort cancel-confirms THAT close before
    its replacement: one live close at any time."""
    clock, feed, broker = await _hard_restart_with_resting_close()
    first = _live_closes(broker)[0]["id"]
    peak = {"n": 0}
    broker.on_submit = lambda n: peak.__setitem__("n", max(peak["n"], len(_live_closes(broker))))
    clock.t += timedelta(minutes=1)
    r2 = make(clock, feed, broker)
    await run_until(r2, clock, PLAN.close - timedelta(seconds=30), max_steps=6000)
    assert peak["n"] <= 1
    assert first in broker.cancels and broker.orders[first]["status"] == "canceled"
    later = [o for o in broker.submits if not o["opening"]][1:]
    assert later, "the last resort sent no replacement"            # replaced, not dropped


# U = unsettled + close_unsettled (ARCHITECT): a day whose ONLY open item is a close in
# close_unsettled is never treated as clean.
async def _closing_day_with_only_a_close_in_u(landed):
    from tests.test_qqq_close_hardening_lost_reply import _C
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed=landed, lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closing" and sess["data"]["close_unsettled"]
    assert not sess["data"].get("unsettled")            # only the close side is open
    return clock, feed, broker


@pytest.mark.asyncio
async def test_u_a_later_start_books_a_close_that_filled_never_flat_without_pnl():
    clock, feed, broker = await _closing_day_with_only_a_close_in_u("filled")
    broker.lookup = "found"
    clock.t = PLAN.entry + timedelta(days=1) - timedelta(hours=3)   # next morning
    r2 = make(clock, feed, broker)
    await r2._resolve_stale(await store.get_session(KEY, DAY))
    sess = await store.get_session(KEY, DAY)
    assert "flat at Alpaca on a later start" not in (sess["reason"] or "")
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_u_a_later_start_with_the_close_still_unknown_never_marks_it_flat():
    clock, feed, broker = await _closing_day_with_only_a_close_in_u("filled")
    clock.t = PLAN.entry + timedelta(days=1) - timedelta(hours=3)
    r2 = make(clock, feed, broker)
    await r2._resolve_stale(await store.get_session(KEY, DAY))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closing" and sess["data"].get("close_unsettled")


@pytest.mark.asyncio
async def test_u_a_paused_worker_keeps_managing_while_a_close_is_unresolved():
    """manage-only (Pause/Stop): an unresolved close keeps the worker running."""
    clock, feed, broker = await _closing_day_with_only_a_close_in_u("resting")
    sess = await store.get_session(KEY, DAY)
    sess["status"] = "closed"                         # e.g. booked otherwise; close still in U
    await store.save(sess)
    r2 = make(clock, feed, broker)
    assert await r2._u_pending() is True
