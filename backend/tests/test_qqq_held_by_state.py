"""Held to expiry is decided from the real state after the close (12-16: 634/635C x65,
both legs ITM, but the 15:55 first pass re-priced the 0.99 mid order and the close
then toggled 1.00 -> 0.91 -> 1.00, so the 15:55-only note never fired and the day took
the "error" path with no provisional loss). At 16:04 _after_close now marks a day held
when its legs are still open at the broker and both legs are ITM, however the last
limit was priced (the PM, 2026-12-16)."""
from datetime import timedelta

import pytest

from tests.test_qqq_mid_rule import _TakeableBroker
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeClock, FakeFeed,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

# The 650/649 put spread, QQQ 640 (both ITM). Mid debit 0.99 (the resting mid order),
# takeable 1.09 -> capped 1.00, so the 15:55 first pass RE-PRICES (no keep-resting note).
Q99 = {SHORT: {"bid": 10.25, "ask": 10.35, "mid": 10.30},
       LONG: {"bid": 9.26, "ask": 9.36, "mid": 9.31}}
# 15:59:15 on 12-16: the takeable dipped to 0.91.
Q91 = {SHORT: {"bid": 10.30, "ask": 10.30, "mid": 10.30},
       LONG: {"bid": 9.39, "ask": 9.39, "mid": 9.39}}


def _at(h, m, s=0):
    return PLAN.close.replace(hour=h, minute=m, second=s)


async def _toggling_day(end_q=Q99, spot=640.0, flat_after_close=False):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _TakeableBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True                                   # nothing fills the close
    feed.quotes, feed.spot_price = {k: dict(v) for k, v in Q99.items()}, spot
    await run_until(r, clock, _at(15, 58, 55), max_steps=2000)
    feed.quotes = {k: dict(v) for k, v in Q91.items()}   # the 0.91 dip (one watcher pass)
    await run_until(r, clock, _at(15, 59, 15), max_steps=200)
    feed.quotes = {k: dict(v) for k, v in end_q.items()}
    if flat_after_close:
        real = broker.leg_quantities

        async def flat(s, l):
            if clock.now() >= PLAN.close + timedelta(minutes=4):   # _after_close: 16:04
                return 0, 0
            return await real(s, l)
        broker.leg_quantities = flat
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=2000)
    sess = await store.get_session(KEY, DAY)
    limits = [t["limit"] for c in sess["data"].get("closes") or [] for t in c.get("tries") or []]
    return r, sess, limits


@pytest.mark.asyncio
async def test_12_16_toggling_close_ending_at_the_cap_is_held_with_a_provisional_loss():
    """(a) the 12-16 sequence: re-priced at 15:55 (no keep-resting note), 0.91, then 1.00
    resting at the close -> expiry_pending with the provisional max loss."""
    r, sess, limits = await _toggling_day(end_q=Q99)
    assert "kept_resting" not in sess["data"]["last_resort"]      # the 15:55 path of 12-16
    assert 0.91 in limits and limits[-1] == 1.00
    assert sess["status"] == "expiry_pending"
    assert sess["data"]["held_to_expiry"]["reason"].startswith("held to expiry at max loss")
    assert sess["data"]["provisional_pnl"]["status"] == "provisional"
    assert sess["realized_pnl"] == sess["data"]["provisional_pnl"]["pnl"] < 0
    assert not any("still open after the close" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_a_day_whose_last_limit_is_below_the_cap_is_still_held():
    """(b) the same, but the 0.91 order is the one resting at the close: decided by the
    state (legs open, both ITM), not by how the last limit was priced."""
    r, sess, limits = await _toggling_day(end_q=Q91)
    assert limits[-1] == 0.91
    assert sess["status"] == "expiry_pending"
    assert sess["data"]["provisional_pnl"]["status"] == "provisional"


@pytest.mark.asyncio
async def test_only_the_short_leg_itm_is_not_held():
    """(c) QQQ between the strikes (649.50: the 650 short put ITM, the 649 long OTM):
    pin risk, the old error path."""
    r, sess, limits = await _toggling_day(end_q=Q99, spot=649.50)
    assert sess["status"] == "error" and sess["reason"] == "position still open after the close"
    assert "provisional_pnl" not in sess["data"]
    assert any("still open after the close" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_legs_flat_at_the_broker_after_the_close_are_not_held():
    """(c) both ITM, but the broker shows the legs flat at 16:04: not held (no legs open
    to expire), the old path."""
    r, sess, limits = await _toggling_day(end_q=Q99, flat_after_close=True)
    assert sess["status"] == "error"
    assert "held_to_expiry" not in sess["data"] and "provisional_pnl" not in sess["data"]
