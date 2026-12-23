"""PR B1 regression (CODE REVIEWER on #188, round 2): P1 a lagging ledger after the close
is retried, never a false verdict; P2/P2b a worker path beside a kill reconcile books once
(the day lock covers every path); P3 a failed commit then one right booking; P4 a cancel
between the booking and the status leaves nothing half done (one transaction); P5 an
after-close booking failing for hours alerts. Plus the round-2 survivors pinned."""
import asyncio
from datetime import timedelta

import pytest

from tests.test_qqq_close_hardening_lost_reply import _C
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeClock, FakeFeed, day_bars, make,
                                          run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class Lag(_C):
    """While ``lag_n`` > 0, leg_quantities answers the pre-fill (1, 1) and counts down;
    lag_n = -1: lags forever."""
    lag_n = 0

    async def leg_quantities(self, s, l):
        out = await super().leg_quantities(s, l)
        if self.lag_n:
            if self.lag_n > 0:
                self.lag_n -= 1
            return (1, 1)
        return out


async def _lost_filled_until(t, **kw):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Lag(feed, landed="filled", lookup="error", listed=False, **kw)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, t, max_steps=8000)
    return clock, feed, broker, r


@pytest.mark.asyncio
@pytest.mark.parametrize("lag_n", [1, 2, -1])
async def test_p1_after_close_ledger_lag_gives_no_false_verdict(lag_n):
    """At 16:04 the lookup recovers; the ledger lags for lag_n reads. Known fill 0.30."""
    clock, feed, broker, r = await _lost_filled_until(PLAN.close + timedelta(minutes=3, seconds=50))
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("close_unsettled"), sess["data"]
    n_sends = len(broker.close_sends) + len(broker.resends)
    broker.lookup, broker.lag_n = "found", lag_n
    await run_until(r, clock, PLAN.close + timedelta(minutes=4, seconds=30), max_steps=300)
    mid = await store.get_session(KEY, DAY)
    print("16:04:30", mid["status"], "|", mid["reason"], "| pnl", mid["realized_pnl"],
          "| U", mid["data"].get("close_unsettled"))
    if lag_n == -1:
        pass
    else:
        broker.lag_n = 0
    await run_until(r, clock, PLAN.close + timedelta(minutes=40), max_steps=300)
    sess = await store.get_session(KEY, DAY)
    print("end", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| exit", sess["data"].get("exit_debit"), "| U", sess["data"].get("close_unsettled"),
          "| booked", sess["data"].get("close_booked"))
    print("alerts", *r.alerts, sep="\n  ")
    assert len(broker.close_sends) + len(broker.resends) == n_sends   # never a new close
    if lag_n != -1:
        assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.30)
        assert not any("position still open" in a or "still open after the close" in a
                       for a in r.alerts), r.alerts


@pytest.mark.asyncio
@pytest.mark.parametrize("rep", range(6))
async def test_p2_worker_resolve_beside_kill_reconcile_loses_pnl(rep):
    """The lock serialises after_kill_reconcile and the after-close resolve only. A worker
    path (here _close -> _resolve_close_unsettled, unlocked) running beside a reconcile on
    the same day: both read the session before either books."""
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup = "found"
    orig_get = broker.get_order

    async def slow_get(oid):
        await asyncio.sleep(0.02)
        return await orig_get(oid)
    broker.get_order = slow_get
    a, b = make(clock, feed, broker), make(clock, feed, broker)
    sa = await store.get_session(KEY, DAY)
    out = await asyncio.gather(a.after_kill_reconcile(DAY),
                               b._resolve_close_unsettled(sa))
    sess = await store.get_session(KEY, DAY)
    print("RACE", out, sess["status"], sess["realized_pnl"], sess["data"].get("close_booked"),
          [(t.status, t.pnl) for t in await trades()])
    assert sess["realized_pnl"] == pytest.approx(-5.0)


@pytest.mark.asyncio
async def test_p3_commit_fails_after_apply_then_next_pass_books_once():
    """close_legs_and_save's write fails after apply() mutated the in-memory session:
    the DB is rolled back; the next pass must book once, right."""
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup = "found"
    real = store.close_legs_and_save

    class _S:
        def __getattr__(self, n):
            return getattr(store, n)
    calls = {"n": 0}

    async def failing(sess, ti, ep, now, apply, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            def bad(b):
                apply(b)
                raise RuntimeError("database is locked")
            return await real(sess, ti, ep, now, bad, **kw)
        return await real(sess, ti, ep, now, apply, **kw)
    r.store = _S()
    r.store.close_legs_and_save = failing
    errs = []
    for _ in range(600):                         # like run_forever: a failed step is retried
        if clock.now() >= PLAN.close + timedelta(minutes=30):
            break
        try:
            await r.step()
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc))
            await clock.sleep(5)
    print("P3 errs", errs)
    sess = await store.get_session(KEY, DAY)
    tr = [(t.status, t.pnl) for t in await trades()]
    print("P3", calls, sess["status"], sess["reason"], sess["realized_pnl"],
          sess["data"].get("close_booked"), tr)
    assert calls["n"] >= 2
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(-5.0)
    assert [t[0] for t in tr] == ["closed", "closed"]


class _SlowSaveAfterBook:
    def __init__(self):
        self.booked = False

    def __getattr__(self, n):
        return getattr(store, n)

    async def close_legs_and_save(self, *a, **k):
        out = await store.close_legs_and_save(*a, **k)
        self.booked = True
        return out

    async def save(self, sess):
        if self.booked:
            await asyncio.sleep(30)          # a slow commit / DB lock wait
        return await store.save(sess)


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["worker", "classify_once", "worker_hold_on"])
async def test_p4_cancel_between_booking_and_status_save(then):
    """The kill hook's timeout lands after close_legs_and_save committed (P&L -5, legs
    closed) but before _settle_close's own save (status closed, exit_debit). A second
    reconcile pass, then the day goes on."""
    from tests.test_qqq_close_hardening_kill import _killed_at
    clock, feed, broker, r = await _killed_at(None, landed="filled", lookup="error",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    broker.lookup = "found"
    r2 = make(clock, feed, broker)
    r2.store = _SlowSaveAfterBook()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(r2.after_kill_reconcile(DAY), 0.3)
    out = await make(clock, feed, broker).after_kill_reconcile(DAY)
    sess = await store.get_session(KEY, DAY)
    print("after 2nd pass", out, sess["status"], sess["realized_pnl"], sess["data"].get("exit_debit"),
          sess["data"].get("open_qty"), [c.get("status") for c in sess["data"].get("closes")])
    if then == "classify_once":
        clock.t = PLAN.close + timedelta(minutes=5)
        r3 = make(clock, feed, broker)
        res = await r3.classify_once(DAY)
        alerts = r3.alerts
    else:
        r3 = make(clock, feed, broker, hold_to_expiry=(then == "worker_hold_on"))
        await run_until(r3, clock, PLAN.close + timedelta(minutes=30), max_steps=600)
        res, alerts = None, r3.alerts
    sess = await store.get_session(KEY, DAY)
    print("END", then, res, sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| exit", sess["data"].get("exit_debit"))
    print("alerts", *alerts, sep="\n  ")
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(-5.0)
    assert not alerts, alerts


class Bad(_C):
    bad = False

    async def leg_quantities(self, s, l):
        if self.bad:
            raise RuntimeError("ledger unreadable")
        return await super().leg_quantities(s, l)


@pytest.mark.asyncio
async def test_p5_after_close_resolver_failing_for_hours_is_never_alerted():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Bad(feed, landed="filled", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=3, seconds=50), max_steps=8000)
    broker.lookup, broker.bad = "found", True
    n0 = len(r.alerts)
    await run_until(r, clock, PLAN.close + timedelta(hours=6), max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    print("P5", clock.now(), sess["status"], sess["reason"], sess["data"].get("close_unsettled"),
          "alerts after 16:04:", r.alerts[n0:])
    assert r.alerts[n0:], "hours of after-close failures, no alert"


@pytest.mark.asyncio
@pytest.mark.parametrize("rep", range(4))
async def test_p2b_restarted_worker_step_beside_kill_reconcile(rep):
    """#189: Kill, then Start within the minute; the +60 s second pass (no running check)
    runs after_kill_reconcile while the restarted worker's step resolves the same close."""
    from tests.test_qqq_close_hardening_kill import _killed_at
    clock, feed, broker, r = await _killed_at(None, landed="filled", lookup="error",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    broker.lookup = "found"
    orig_get = broker.get_order

    async def slow_get(oid):
        await asyncio.sleep(0.01)
        return await orig_get(oid)
    broker.get_order = slow_get
    worker, hook = make(clock, feed, broker), make(clock, feed, broker)
    await worker.startup()
    out = await asyncio.gather(worker.step(), hook.after_kill_reconcile(DAY))
    sess = await store.get_session(KEY, DAY)
    tr = [(t.status, t.pnl) for t in await trades()]
    print("P2B", out, sess["status"], sess["realized_pnl"], sess["data"].get("close_booked"),
          sess["data"].get("fees_booked") if "fees_booked" in sess["data"] else "", tr,
          worker.alerts, len(broker.close_sends))
    assert sess["realized_pnl"] == pytest.approx(sum(p for _, p in tr))
    assert sess["realized_pnl"] == pytest.approx(-5.0)



# --- round-2 survivors ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_m15_m16_close_legs_and_save_refuses_a_stale_or_already_booked_copy():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    sess = await store.get_session(KEY, DAY)
    ti = sess["data"]["trade_ids"]
    applied = []
    stored = await store.get_session(KEY, DAY)     # another path booked the drop: open_qty 0
    stored["data"]["open_qty"] = 0
    await store.save(stored)
    out = await store.close_legs_and_save(sess, ti, {"sell": 0.5, "buy": 0.2}, clock.now(),
                                          applied.append, expected_open=1)
    assert out is None and applied == [] and [t.status for t in await trades()] == ["open"] * 2
    stored["data"]["open_qty"] = 1
    stored["status"] = "settled"                               # expiry-booked: a stale copy
    await store.save(stored)
    out = await store.close_legs_and_save(sess, ti, {"sell": 0.5, "buy": 0.2}, clock.now(),
                                          applied.append, expected_open=1)
    assert out is None and applied == [] and [t.status for t in await trades()] == ["open"] * 2


@pytest.mark.asyncio
async def test_m17_m18_the_booking_writes_pnl_and_data_in_the_transaction():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    sess = await store.get_session(KEY, DAY)

    def apply(booked):
        sess["realized_pnl"] = booked
        sess["data"]["close_booked"] = {"o2": 1}
    await store.close_legs_and_save(sess, sess["data"]["trade_ids"], {"sell": 0.5, "buy": 0.2},
                                    clock.now(), apply, expected_open=1)
    row = await store.get_session(KEY, DAY)
    assert row["realized_pnl"] == pytest.approx(-5.0) and row["data"]["close_booked"] == {"o2": 1}


@pytest.mark.asyncio
async def test_m06_m09_an_after_close_booking_error_is_never_the_still_open_verdict():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Bad(feed, landed="filled", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=3, seconds=50), max_steps=8000)
    broker.lookup, broker.bad = "found", True
    await run_until(r, clock, PLAN.close + timedelta(minutes=8), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closing", (sess["status"], sess["reason"])
    assert not any("still open after the close" in a for a in r.alerts), r.alerts
    broker.bad = False                                      # the ledger answers again
    await run_until(r, clock, PLAN.close + timedelta(minutes=12), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(-5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("rep", range(3))
async def test_m07_m08_the_16_04_one_shot_beside_a_kill_reconcile_books_once(rep):
    clock, feed, broker, r = await _lost_filled_until(PLAN.close + timedelta(minutes=3, seconds=50))
    broker.lookup = "found"
    orig_get = broker.get_order

    async def slow_get(oid):
        await asyncio.sleep(0.01)
        return await orig_get(oid)
    broker.get_order = slow_get
    clock.t = PLAN.close + timedelta(minutes=5)
    a, b = make(clock, feed, broker), make(clock, feed, broker)
    await asyncio.gather(a.classify_once(DAY), b.after_kill_reconcile(DAY))
    sess = await store.get_session(KEY, DAY)
    tr = [(t.status, t.pnl) for t in await trades()]
    assert sess["realized_pnl"] == pytest.approx(sum(p for _, p in tr))
    assert sess["realized_pnl"] == pytest.approx(-5.0)


@pytest.mark.asyncio
async def test_m04_a_close_waiting_on_the_ledger_keeps_no_found_record():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup, broker.lag_n = "found", -1                 # the ledger never catches up
    sess = await store.get_session(KEY, DAY)
    await r._resolve_close_unsettled(sess)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["close_unsettled"][0]["state"] == "filled_unbooked"
    assert not [c for c in sess["data"]["closes"] if c.get("status") == "filled_found"]


# The day lock and the refresh are their own layer beside close_legs_and_save's booked-id
# guard (CODE REVIEWER: "both is best") - pinned directly.
def _overlap_spy(r, name):
    seen = {"in": 0, "max": 0}
    real = getattr(r, name)

    async def spy(*a, **kw):
        seen["in"] += 1
        seen["max"] = max(seen["max"], seen["in"])
        try:
            await asyncio.sleep(0.01)
            return await real(*a, **kw)
        finally:
            seen["in"] -= 1
    setattr(r, name, spy)
    return seen


@pytest.mark.asyncio
async def test_lock_two_resolves_of_a_day_never_overlap():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup = "found"
    a, b = make(clock, feed, broker), make(clock, feed, broker)
    sa, sb = await store.get_session(KEY, DAY), await store.get_session(KEY, DAY)
    seen_a, seen_b = _overlap_spy(a, "_resolve_close_unsettled_locked"), {"max": 0}
    shared = seen_a
    real_b = b._resolve_close_unsettled_locked

    async def spy_b(*x, **kw):
        shared["in"] += 1
        shared["max"] = max(shared["max"], shared["in"])
        try:
            await asyncio.sleep(0.01)
            return await real_b(*x, **kw)
        finally:
            shared["in"] -= 1
    b._resolve_close_unsettled_locked = spy_b
    await asyncio.gather(a._resolve_close_unsettled(sa), b._resolve_close_unsettled(sb))
    assert shared["max"] == 1


@pytest.mark.asyncio
async def test_lock_two_settles_of_a_day_never_overlap():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    a, b = make(clock, feed, broker), make(clock, feed, broker)
    shared = {"in": 0, "max": 0}
    for x in (a, b):
        real = x._settle_close_locked

        async def spy(*args, _real=real, **kw):
            shared["in"] += 1
            shared["max"] = max(shared["max"], shared["in"])
            try:
                await asyncio.sleep(0.01)
                return await _real(*args, **kw)
            finally:
                shared["in"] -= 1
        x._settle_close_locked = spy
    work = {"order_ids": [], "fill_price": None, "leg_prices": {}, "last_limit": 0.3}
    await asyncio.gather(a._settle_close(await store.get_session(KEY, DAY), dict(work), "final"),
                         b._settle_close(await store.get_session(KEY, DAY), dict(work), "final"))
    assert shared["max"] == 1


@pytest.mark.asyncio
async def test_lock_the_after_close_resolve_waits_for_a_reconcile():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close + timedelta(minutes=3, seconds=50))
    broker.lookup = "found"
    clock.t = PLAN.close + timedelta(minutes=5)
    a, b = make(clock, feed, broker), make(clock, feed, broker)
    shared = {"in": 0, "max": 0}
    for x in (a, b):
        real = x._resolve_close_unsettled_locked

        async def spy(*args, _real=real, **kw):
            shared["in"] += 1
            shared["max"] = max(shared["max"], shared["in"])
            try:
                await asyncio.sleep(0.01)
                return await _real(*args, **kw)
            finally:
                shared["in"] -= 1
        x._resolve_close_unsettled_locked = spy
    await asyncio.gather(a.classify_once(DAY), b.after_kill_reconcile(DAY))
    assert shared["max"] == 1


@pytest.mark.asyncio
async def test_refresh_a_stale_copy_never_attempts_a_second_booking():
    """The resolver takes the stored booking fields first: a copy read before another path
    booked the close sees it booked and never calls the store to book it again."""
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup = "found"
    stale = await store.get_session(KEY, DAY)                    # read before the booking
    assert await make(clock, feed, broker).after_kill_reconcile(DAY) == []
    calls = []
    real = store.close_legs_and_save

    class _S:
        def __getattr__(self, n):
            return getattr(store, n)

        async def close_legs_and_save(self, *a, **kw):
            calls.append(1)
            return await real(*a, **kw)
    w = make(clock, feed, broker)
    w.store = _S()
    await w._resolve_close_unsettled(stale)
    assert calls == [] and stale["realized_pnl"] == pytest.approx(-5.0)
    assert not stale["data"].get("close_unsettled")
    assert stale["data"]["open_qty"] == 0                       # R10: open_qty refreshed too


@pytest.mark.asyncio
async def test_refresh_a_refused_booking_gives_the_caller_the_stored_pnl():
    clock, feed, broker, r = await _lost_filled_until(PLAN.close_deadline + timedelta(seconds=30))
    broker.lookup = "found"
    stale = await store.get_session(KEY, DAY)
    assert await make(clock, feed, broker).after_kill_reconcile(DAY) == []
    oid = next(iter((await store.get_session(KEY, DAY))["data"]["close_booked"]))
    o = await broker.get_order(oid)
    w = make(clock, feed, broker)
    rec = w._found_close(stale["data"], o)
    await w._settle_close_locked(stale, rec, "final")             # refused: already booked
    assert stale["realized_pnl"] == pytest.approx(-5.0) and stale["status"] == "closed"
