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


AFTER_CLOSE = PLAN.close + timedelta(minutes=4)            # _after_close runs at 16:04


def _from_1604(broker, clock, name, value):
    """From 16:04 the broker's ``name`` read returns ``value`` (a tuple), or raises it."""
    real = getattr(broker, name)

    async def read(s, l):
        if clock.now() >= AFTER_CLOSE:
            if isinstance(value, Exception):
                raise value
            return value
        return await real(s, l)
    setattr(broker, name, read)


async def _toggling_day(end_q=Q99, spot=640.0, flat_after_close=False, legs=None,
                        account=None, qty=1, restart=False):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _TakeableBroker(feed)
    r = make(clock, feed, broker, max_contracts=qty)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True                                   # nothing fills the close
    feed.quotes, feed.spot_price = {k: dict(v) for k, v in Q99.items()}, spot
    await run_until(r, clock, _at(15, 58, 55), max_steps=2000)
    feed.quotes = {k: dict(v) for k, v in Q91.items()}   # the 0.91 dip (one watcher pass)
    await run_until(r, clock, _at(15, 59, 15), max_steps=200)
    feed.quotes = {k: dict(v) for k, v in end_q.items()}
    if flat_after_close:
        legs = (0, 0)
    if legs is not None:
        _from_1604(broker, clock, "leg_quantities", legs)
    if account is not None:
        _from_1604(broker, clock, "account_leg_quantities", account)
    if restart:
        # The runner is down across 16:04 (no watcher pass after 16:00); a fresh runner
        # first steps at 16:06 and goes straight to _after_close via step().
        await run_until(r, clock, PLAN.close - timedelta(seconds=10), max_steps=2000)
        clock.t = PLAN.close + timedelta(minutes=6)
        r = make(clock, feed, broker, max_contracts=qty)
        await run_until(r, clock, PLAN.close + timedelta(minutes=7), max_steps=50)
    else:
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
    assert not any("still open after the close (Alpaca paper)" in m for m in r.alerts)
    assert any("held to expiry at max loss" in m and "both legs ITM" in m for m in r.alerts)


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



# --- CODE REVIEWER S1/S2 on #152: only the WHOLE spread, confirmed by ledger and account --
@pytest.mark.asyncio
@pytest.mark.parametrize("legs", [(1, 0), (0, 1)])
async def test_one_leg_open_after_the_close_is_not_held(legs):
    r, sess, limits = await _toggling_day(legs=legs)
    assert sess["status"] == "error" and "provisional_pnl" not in sess["data"]


@pytest.mark.asyncio
async def test_partial_or_mismatched_legs_are_not_held():
    """3 spreads entered, the ledger holds 1/1 (a late partial close not yet settled) or
    3 short vs 2 long: not the clean max-loss hold -> error, nothing provisional."""
    for legs in ((1, 1), (3, 2)):
        await store_reset()
        r, sess, limits = await _toggling_day(qty=3, legs=legs)
        assert sess["status"] == "error" and "provisional_pnl" not in sess["data"], legs


@pytest.mark.asyncio
async def test_a_leg_read_error_at_1604_is_not_held():
    r, sess, limits = await _toggling_day(legs=RuntimeError("Alpaca ledger read timed out"))
    assert sess["status"] == "error" and "held_to_expiry" not in sess["data"]


@pytest.mark.asyncio
async def test_an_account_that_disagrees_with_the_ledger_is_not_held():
    """The ledger still holds the legs but the account is flat (an untagged manual close
    after 15:55): not held."""
    r, sess, limits = await _toggling_day(account=(0, 0))
    assert sess["status"] == "error" and "provisional_pnl" not in sess["data"]


@pytest.mark.asyncio
async def test_a_runner_down_across_1604_still_decides_from_the_state():
    """A restart that first reaches _after_close at 16:06 via step(): the 12-16 state
    (whole spread open, both ITM) is held; partial legs are not."""
    r, sess, limits = await _toggling_day(restart=True)
    assert sess["status"] == "expiry_pending"
    assert sess["data"]["provisional_pnl"]["status"] == "provisional"
    await store_reset()
    r, sess, limits = await _toggling_day(restart=True, qty=3, legs=(1, 1))
    assert sess["status"] == "error" and "provisional_pnl" not in sess["data"]


async def store_reset():
    """A fresh day for a second scenario inside one test."""
    from tests.test_qqq_spread_runner import clean_db as _fixture  # noqa: F401
    from sqlalchemy import delete
    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession, TradeRecord
    async with session_scope() as db:
        await db.execute(delete(QqqSpreadSession))
        await db.execute(delete(TradeRecord))
