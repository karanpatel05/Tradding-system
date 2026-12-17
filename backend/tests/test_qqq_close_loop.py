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


# --- CODE REVIEWER on #159 --------------------------------------------------------------
def _orphan(broker, stuck):
    """A close left resting by an earlier process (not in data.closes) whose cancel
    stays pending_cancel while ``stuck["on"]``."""
    broker.orders["old"] = {"id": "old", "status": "new", "qty": 1, "price": 0.20,
                            "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0",
                            "legs": []}
    real_cancel = broker.cancel_confirmed

    async def sticky(oid, wait=6.0, step=0.25):
        o = broker.orders[oid]
        if oid == "old" and stuck["on"] and o["status"] == "new":
            broker.cancels.append(oid)
            return {**dict(o), "status": "pending_cancel"}
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = sticky


def _fill_close(broker, oid, short=0.30, long=0.10):
    o = broker.orders[oid]
    o.update(status="filled", filled_qty=str(o["qty"]),
             filled_avg_price=str(round(short - long, 4)),
             legs=[{"symbol": SHORT, "filled_avg_price": str(short)},
                   {"symbol": LONG, "filled_avg_price": str(long)}])
    broker.net[SHORT] += o["qty"]
    broker.net[LONG] -= o["qty"]


@pytest.mark.asyncio
async def test_review1_a_blocked_close_that_fills_is_booked_not_a_crash_loop():
    """#1: the blocked orphan close fills at 15:58; the watcher books it at ITS prices
    (0.20 debit) - no step raises, the day is closed with P&L."""
    clock, feed, broker, r = await _open_day()
    stuck = {"on": True}
    _orphan(broker, stuck)
    await run_until(r, clock, PLAN.close - timedelta(minutes=2), max_steps=4000)
    _fill_close(broker, "old")
    await run_until(r, clock, PLAN.close - timedelta(seconds=10), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.20)
    assert sess["realized_pnl"] == pytest.approx((0.25 - 0.20) * 100)
    assert "close_blocked" not in sess["data"]
    assert not [o for o in broker.submits if not o["opening"]]


@pytest.mark.asyncio
async def test_review2_a_retried_cancel_that_finds_the_close_filled_books_its_pnl():
    """#2: the retried cancel returns the orphan FILLED: booked at its prices, never
    'already flat' with no P&L."""
    clock, feed, broker, r = await _open_day()
    stuck = {"on": True}
    _orphan(broker, stuck)
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=40), max_steps=4000)
    _fill_close(broker, "old")
    stuck["on"] = False
    real_lq = broker.leg_quantities
    seen = {"n": 0}

    async def lagging(s, l):                 # the watcher's own read still shows it held
        seen["n"] += 1
        if seen["n"] == 1:
            return 1, 1
        return await real_lq(s, l)
    broker.leg_quantities = lagging
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(5.0)
    assert "already flat" not in sess["reason"]


@pytest.mark.asyncio
async def test_review3_m7_m8c_the_block_clears_and_the_close_goes_out_at_the_mid():
    """#3: blocked from 15:50; the cancel confirms at ~15:51 - the flag is cleared and
    the next close is sent by _close at the mid rule (no last resort before 15:55)."""
    clock, feed, broker, r = await _open_day()
    stuck = {"on": True}
    _orphan(broker, stuck)
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=50), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["data"]["close_blocked"] == {"id": "old"}
    stuck["on"] = False
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert "close_blocked" not in sess["data"] and not sess["data"].get("last_resort")
    closes = [o for o in broker.submits if not o["opening"]]
    assert len(closes) == 1 and closes[0]["price"] == 0.25          # the mid rule
    assert sess["status"] == "closed"


@pytest.mark.asyncio
async def test_review4_a_close_alpaca_accepts_then_cancels_backs_off_and_caps():
    """#4: every close is accepted and then canceled by Alpaca (order_canceled): it is a
    refused close - backed off and capped, never resent every second."""
    clock, feed, broker, r = await _open_day()
    real_submit = broker.submit_spread

    async def killed(s, l, qty, price, opening, **kw):
        out = await real_submit(s, l, qty, price, opening)
        if not opening and out.get("transmitted"):
            broker.orders[out["order_id"]]["status"] = "canceled"
        return out
    broker.submit_spread = killed
    await run_until(r, clock, PLAN.close - timedelta(seconds=10), max_steps=8000)
    closes = [o for o in broker.submits if not o["opening"]]
    assert 2 <= len(closes) <= 5                                       # cap 4 (+ the first)
    assert any("REJECTED" in m for m in r.alerts)
    assert not any("left working" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_m10_no_reattempt_while_a_close_is_working_before_1555():
    """M10: the 15:50 close rests unfilled; before 15:55 nothing else is sent."""
    clock, feed, broker, r = await _open_day()
    feed.quotes[SHORT]["mid"] = 0.60                                   # it rests
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=2), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert len(sess["data"]["closes"]) == 1                            # one close run only
    working = [o for o in broker.orders.values() if not o["opening"] and o["status"] == "new"]
    assert len(working) == 1
    assert not sess["data"].get("last_resort")


@pytest.mark.asyncio
async def test_review_a3_a_one_sided_ledger_drop_without_a_close_never_spins():
    """a3: from 15:46 the ledger shows one leg gone with no close order (a residual).
    The watcher must pace itself (no MIN_PASS-only loop) and alert once."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=4), max_steps=4000)
    broker.net[LONG] = 0                                   # the long leg is gone
    calls = {"n": 0}
    real = broker.leg_quantities

    async def counted(s, l):
        if clock.now() >= PLAN.final_close:
            calls["n"] += 1
        return await real(s, l)
    broker.leg_quantities = counted
    for _ in range(3000):
        if clock.now() >= PLAN.close + timedelta(minutes=3):
            break
        await r.step()
    minutes = (min(clock.now(), PLAN.close + timedelta(minutes=3))
               - PLAN.final_close).total_seconds() / 60
    assert clock.now() >= PLAN.close                       # time advanced
    assert calls["n"] / minutes <= 60
    assert len([m for m in r.alerts if "residual leg" in m]) == 1
    assert not any("no fill price is known" in m for m in r.alerts)
