"""PR B2a, CODE REVIEWER round 1 on #195 (hold_to_expiry OFF).

entry-1 (blocking): C15's wait is bounded - it holds only while entry work is left to
    fold the excess, and never past 15:55; otherwise the close sends what the account and
    the ledger hold and says once that the excess isn't booked. Never a hold-OFF day with
    no close and no alert (a lost entry reply looked up "missing" that landed in part).
send-1: a day abandoned at the cap stays abandoned across a restart - no new re-prices,
    no second ABANDONED alert, the named kept close untouched.
send-4 pins: M07 (a 429 burst on a 15:50-15:55 re-price outlasting the resend window is
    never counted) and M29 (the reused listing never holds the order just cancelled).
"""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
from tests.test_qqq_close_hardening_b2a_c7 import _step_checked, open_day
from tests.test_qqq_close_hardening_b2a_review import (_cancels, _refuse_close_unless,
                                                       _to_last_resort)
from tests.test_qqq_recovery_table import _day, _fill
from tests.test_qqq_spread_runner import DAY, KEY, PLAN, SHORT, make, run_until, store
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("qty", [2, 3])
@pytest.mark.parametrize("fill_at", [(15, 30), (15, 49)])
async def test_entry1_unfoldable_excess_still_closes_and_alerts_once(qty, fill_at):
    """The entry's first reply is lost; it landed 1-filled and the lookup says "missing"
    (U dropped, open_qty 1); the rest fills later. Nothing can fold the excess: the 15:50
    close still goes out for everything held, the day ends flat, one alert says the
    excess needs booking by hand - never 39 quiet waits and an open day at the bell."""
    clock, feed, broker, r = _day(dict(lose=True, landed="partial", lookup="missing",
                                       listed=True, fill_open=True), qty=qty)
    await run_until(r, clock, PLAN.final_close.replace(hour=fill_at[0], minute=fill_at[1]),
                    max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("open_qty") == 1 and not sess["data"].get("unsettled")
    lost = broker.orders[broker.lost]
    if lost["status"] in ("new", "partially_filled"):
        _fill(broker, lost, lost["qty"])
    await run_until(r, clock, PLAN.close + timedelta(minutes=8), max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    closes = [o for o in broker.submits if not o["opening"]]
    assert closes and closes[0]["qty"] == qty
    assert not [j for j in r.journal if "close waits" in j]
    assert all(v == 0 for v in broker.net.values()), broker.net
    unbooked = [a for a in r.alerts if "need booking by hand" in a]
    assert len(unbooked) == 1 and f"hold {qty} spreads" in unbooked[0]
    assert sess["status"] not in ("open", "closing")


@pytest.mark.asyncio
async def test_entry1_the_wait_ends_at_1555_even_with_entry_work_left():
    """Entry work is still pending but never folds the excess (its re-check keeps
    failing): the wait ends at 15:55 - the close sends what is held, alerted once."""
    from tests.test_qqq_close_hardening_b2a_c15 import _e12p
    clock, feed, broker, r = _e12p()                       # qty 2, 1 filled, sticky cancel
    await run_until(r, clock, PLAN.final_close, max_steps=12000)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    r._entry_pending = lambda sess: True                  # work left, never folded
    real = r._u_recheck if hasattr(r, "_u_recheck") else None

    async def never(*a, **k):
        return None
    if real is not None:
        r._u_recheck = never
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=12000)
    closes = [o for o in broker.submits if not o["opening"]]
    assert closes and closes[0]["qty"] == 2
    t_waits = [j for j in r.journal if "close waits" in j]
    assert t_waits                                         # it did wait while bounded
    assert len([a for a in r.alerts if "need booking by hand" in a]) == 1


@pytest.mark.asyncio
async def test_send1_an_abandoned_day_stays_abandoned_after_a_restart():
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    old = float(broker.resting_closes()[0]["price"])
    _refuse_close_unless(broker, clock, old, since=PLAN.close_deadline)
    while clock.now() < PLAN.close_deadline + timedelta(minutes=2):
        await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("close_abandoned")
    [kept] = broker.resting_closes()
    c0 = len(_cancels(broker))
    r2 = make(clock, feed, broker)                         # the worker restarts
    while clock.now() < PLAN.close - timedelta(seconds=25):
        await r2.step()
    assert r2._close_rejects == CLOSE_MAX_REJECTS
    assert len(_cancels(broker)) == c0                     # the kept close untouched
    assert [o["id"] for o in broker.resting_closes()] == [kept["id"]]
    assert not [a for a in r2.alerts if "ABANDONED" in a]  # never a second, other order
    await run_until(r2, clock, PLAN.close + timedelta(minutes=6), max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "expiry_pending", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_m07_a_429_burst_on_a_1550_reprice_is_never_counted():
    """15:50-15:55: the mid moves, and from the re-price on every close send is a 429 past
    15:55 - longer than the old-limit resend's window (the 15:50 close's deadline): the
    re-price ends rate_limited, never counted toward the cap, never a REJECTED alert."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    base = feed.option_quotes

    async def moved(occs, expiry, max_age=30):
        q = await base(occs, expiry, max_age)
        if SHORT in q and clock.now() >= PLAN.final_close + timedelta(seconds=10):
            q[SHORT] = {"bid": .47, "ask": .51, "mid": .49}
        return q
    feed.option_quotes = moved
    real = broker.submit_spread
    burst = (PLAN.final_close + timedelta(seconds=8), PLAN.close_deadline + timedelta(seconds=20))

    async def submit(s, l, qty, price, opening, **kw):
        if not opening and burst[0] <= clock.now() < burst[1]:
            return {"transmitted": False, "http_status": 429,
                    "detail": "rejected by Alpaca: rate limited"}
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    while clock.now() < PLAN.close_deadline + timedelta(seconds=10):
        await r.step()
    sess = await store.get_session(KEY, DAY)
    assert "rate_limited" in [c.get("status") for c in sess["data"]["closes"]]
    assert r._close_rejects == 0
    assert not [a for a in r.alerts if "REJECTED" in a or "ABANDONED" in a]


@pytest.mark.asyncio
async def test_m29_the_reused_listing_never_holds_the_order_just_cancelled():
    """After the last resort's confirmed cancel, a second cancel of that same order would
    be a read between cancel and send - if it failed, nothing would rest."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    real = broker.cancel_confirmed
    seen = {}

    async def cancel(oid, wait=6.0, step=0.25):
        if oid in seen and clock.now() >= PLAN.close_deadline:
            return None                              # a second cancel of it fails
        out = await real(oid, wait, step)
        if clock.now() >= PLAN.close_deadline:
            seen[oid] = clock.now()
        return out
    broker.cancel_confirmed = cancel
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=30):
        await _step_checked(r, broker, viol, "m29")
    assert not viol
    assert len(broker.resting_closes()) == 1
