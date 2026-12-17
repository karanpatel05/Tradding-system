"""The 15:50/15:55 close path must never spin, double a close, or alert falsely (the
#154 adversarial review, rows C9, C11, C12, C14 of ARCHITECT's state machine; all four
were on main)."""
import asyncio
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


async def _open_day():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_c9_c14_a_residual_leg_backs_off_and_alerts_once():
    """C9: the account holds only one leg (closed outside the app) while the ledger holds
    both. The watcher must back off between passes and alert once - never spin with one
    alert per pass. C14: no 'close order is left working' alert, as none was sent."""
    clock, feed, broker, r = await _open_day()
    broker.account = (1, 0)
    for _ in range(300):
        await r.step()
    assert clock.now() >= PLAN.final_close + timedelta(minutes=2)     # time advanced
    assert len([m for m in r.alerts if "residual leg" in m]) == 1
    assert not any("left working" in m for m in r.alerts)
    assert not [o for o in broker.submits if not o["opening"]]        # no order sent


@pytest.mark.asyncio
async def test_c9_run_forever_never_spins_even_if_a_step_returns_at_once():
    """The per-pass floor: whatever a step does, a pass of the worker loop takes at
    least a second."""
    clock = FakeClock(PLAN.entry)
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed))
    passes = 0

    async def instant_step():
        nonlocal passes
        passes += 1
        if passes >= 50:
            raise asyncio.CancelledError
    r.step = instant_step

    async def nothing():
        return None
    r.startup = nothing
    with pytest.raises(asyncio.CancelledError):
        await r.run_forever()
    assert (clock.now() - PLAN.entry).total_seconds() >= 49


@pytest.mark.asyncio
async def test_c11_no_new_close_while_a_listed_close_cancel_is_unconfirmed():
    """C11: a close still rests (an earlier process's, its cancel failed) and its cancel
    now stays pending_cancel. No new close is sent while it may still fill; the watcher
    retries with a back-off."""
    clock, feed, broker, r = await _open_day()
    broker.orders["old"] = {"id": "old", "status": "new", "qty": 1, "price": 0.01,
                            "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0",
                            "legs": []}
    real_cancel = broker.cancel_confirmed

    async def sticky(oid, wait=6.0, step=0.25):
        if oid == "old":
            broker.cancels.append(oid)
            return {**dict(broker.orders[oid]), "status": "pending_cancel"}
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = sticky
    for _ in range(300):
        if clock.now() >= PLAN.close - timedelta(seconds=20):
            break
        await r.step()
    assert not [o for o in broker.submits if not o["opening"]]        # never a 2nd close
    assert broker.cancels.count("old") >= 2                           # retried
    assert broker.cancels.count("old") < 100                          # backed off
    assert len([m for m in r.alerts if "not confirmed" in m]) == 1    # alerted once
    assert not any("left working" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_c11_the_close_is_sent_once_the_cancel_confirms():
    clock, feed, broker, r = await _open_day()
    broker.orders["old"] = {"id": "old", "status": "new", "qty": 1, "price": 0.01,
                            "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0",
                            "legs": []}
    real_cancel = broker.cancel_confirmed
    stuck = {"on": True}

    async def sticky(oid, wait=6.0, step=0.25):
        if oid == "old" and stuck["on"]:
            broker.cancels.append(oid)
            return {**dict(broker.orders[oid]), "status": "pending_cancel"}
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = sticky
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=40), max_steps=4000)
    assert not [o for o in broker.submits if not o["opening"]]
    stuck["on"] = False                                               # Alpaca confirms
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    assert broker.orders["old"]["status"] == "canceled"
    assert len([o for o in broker.submits if not o["opening"]]) == 1
    assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
async def test_c12_no_last_resort_before_1555_after_a_rejected_close():
    """C12: the 15:50 close is rejected once, then the re-attempt rests unfilled. The
    15:55 last resort (takeable price) must not start before 15:55, and nothing is
    cancelled and replaced at an unchanged limit."""
    clock, feed, broker, r = await _open_day()
    broker.reject_closes = "some rejection"
    feed.quotes[SHORT]["mid"] = 0.60                                  # closes rest unfilled
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=3), max_steps=4000)
    broker.reject_closes = None
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert not sess["data"].get("last_resort")
    sent = [o for o in broker.submits if not o["opening"] and not o.get("rejected")]
    assert len(sent) <= 2, [(o["price"]) for o in sent]               # no replace churn
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("last_resort")                            # it does run at 15:55
