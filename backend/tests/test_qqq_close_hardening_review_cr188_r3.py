"""PR B1 regression (CODE REVIEWER on #188, round 3): a close booked in PART books its later
fill - close_booked is per order AND quantity, and the store refuses by open_qty, not by
id - whether the rest fills on the same order or on its re-price replacement, in the same
worker or a restarted one. Plus the round-3 nits pinned."""
import asyncio
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class R(FakeBroker):
    """Close A (qty 2) is cancelled at its first re-price with 1 of 2 filled (0.20 debit);
    replacement B (qty 1) rests to the 15:55 deadline (the partial is booked then); B
    fills (0.30) once the clock is past 15:55:01 - before the last resort replaces it."""

    def __init__(self, feed):
        super().__init__(feed)
        self.hold, self.A, self.B = False, None, None

    def _maybe_fill(self, o):
        if self.hold and not o["opening"]:
            return
        super()._maybe_fill(o)

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        out = await super().submit_spread(s, l, qty, price, opening)
        if not opening and out.get("transmitted"):
            if self.A is None:
                self.A = out["order_id"]
            elif self.B is None:
                self.B = out["order_id"]
        return out

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        if oid == self.A and o["status"] == "new":
            o.update(status="canceled", filled_qty="1", filled_avg_price="0.2",
                     legs=[{"symbol": o["s"], "filled_avg_price": "0.3"},
                           {"symbol": o["l"], "filled_avg_price": "0.1"}])
            self.net[o["s"]] += 1
            self.net[o["l"]] -= 1
            self.cancels.append(oid)
            return dict(o)
        return await super().cancel_confirmed(oid, wait, step)

    def fill_b(self):
        o = self.orders[self.B]
        if o["status"] != "new":
            return
        o.update(status="filled", filled_qty="1", filled_avg_price="0.3",
                 legs=[{"symbol": o["s"], "filled_avg_price": "0.4"},
                       {"symbol": o["l"], "filled_avg_price": "0.1"}])
        self.net[o["s"]] += 1
        self.net[o["l"]] -= 1

    async def leg_quantities(self, s, l):
        if (self.B and self.feed.clock.now() >= PLAN.close_deadline + timedelta(seconds=1)):
            self.fill_b()
        return await super().leg_quantities(s, l)


@pytest.mark.asyncio
async def test_r3_c1_partial_then_replacement_fills_is_booked():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = R(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.hold = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    tr = [(t.quantity, t.exit_price, t.pnl, t.status) for t in await trades()]
    print("A", broker.A, "B", broker.B, broker.orders.get(broker.B, {}).get("status"),
          "net", broker.net)
    print("status", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| open_qty", sess["data"].get("open_qty"), "| booked", sess["data"].get("close_booked"))
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("working_order_id"),
                      c.get("fill_price")) for c in sess["data"].get("closes") or []])
    print("trades", tr)
    print("alerts", *r.alerts, sep="\n  ")
    print("journal", *[j for j in r.journal][-12:], sep="\n  ")
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert sess["data"].get("open_qty") == 0
    assert sess["realized_pnl"] == pytest.approx(sum(t[2] or 0 for t in tr))


@pytest.mark.asyncio
async def test_r3_c2_same_order_partial_then_rest_direct():
    """Direct: one close order W (qty 2) fills 1 (booked by the watcher), then the rest.
    Mirrors _watch_once's sequence on the same working order id."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == 2
    s, l = sess["data"]["signal"]["short_symbol"], sess["data"]["signal"]["long_symbol"]
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.3,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3",
                          "legs": [{"symbol": s, "filled_avg_price": "0.4"},
                                   {"symbol": l, "filled_avg_price": "0.1"}]}
    broker.net[s] += 1
    broker.net[l] -= 1
    sess["status"] = "closing"
    sess["data"]["closes"] = [{"stage": "final", "status": "working_at_deadline",
                               "working_order_id": "W", "order_ids": ["W"], "filled": 0,
                               "fill_price": None, "leg_prices": {}, "last_limit": 0.3}]
    await store.save(sess)
    clock.t = PLAN.close_deadline + timedelta(seconds=30)
    await r._watch_once(PLAN, sess, clock.now())
    mid = await store.get_session(KEY, DAY)
    print("after partial", mid["status"], mid["realized_pnl"], mid["data"].get("open_qty"),
          mid["data"].get("close_booked"))
    assert mid["data"]["open_qty"] == 1
    o = broker.orders["W"]
    o.update(status="filled", filled_qty="2", filled_avg_price="0.3")
    broker.net[s] += 1
    broker.net[l] -= 1
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    end = await store.get_session(KEY, DAY)
    tr = [(t.quantity, t.exit_price, t.pnl, t.status) for t in await trades()]
    print("end", end["status"], "|", end["reason"], "| pnl", end["realized_pnl"],
          "| open_qty", end["data"].get("open_qty"), "| trades", tr)
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0


async def _two_open():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == 2
    s, l = sess["data"]["signal"]["short_symbol"], sess["data"]["signal"]["long_symbol"]
    return clock, feed, broker, r, sess, s, l


def _fill(broker, s, l, n):
    broker.net[s] += n
    broker.net[l] -= n


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["same_order", "reprice_A_B"])
async def test_r3_c3_partial_then_rest_end_of_day(variant):
    """The worker runs on to 16:30 after: 1 of 2 booked at 15:55 by _close's deadline
    settle, then the rest fills on the working order. Expected: closed, open_qty 0, the
    session P&L == the leg records' sum, both contracts booked."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    leg = lambda sp, lp: [{"symbol": s, "filled_avg_price": str(sp)},
                          {"symbol": l, "filled_avg_price": str(lp)}]
    if variant == "same_order":
        broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.3,
                              "opening": False, "s": s, "l": l, "filled_qty": "1",
                              "filled_avg_price": "0.3", "legs": leg(0.4, 0.1)}
        work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "W",
                "order_ids": ["W"], "filled": 0, "fill_price": None, "leg_prices": {},
                "last_limit": 0.3}
        u = [{"id": "W", "ref": "c1", "side": "close", "state": "resting"}]
        last = "W"
    else:
        broker.orders["A"] = {"id": "A", "status": "canceled", "qty": 2, "price": 0.2,
                              "opening": False, "s": s, "l": l, "filled_qty": "1",
                              "filled_avg_price": "0.2", "legs": leg(0.3, 0.1)}
        broker.orders["B"] = {"id": "B", "status": "partially_filled", "qty": 1, "price": 0.3,
                              "opening": False, "s": s, "l": l, "filled_qty": "0", "legs": []}
        work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "B",
                "order_ids": ["A", "B"], "filled": 1, "fill_price": 0.2,
                "leg_prices": {s: 0.3, l: 0.1}, "last_limit": 0.3}
        u = [{"id": "B", "ref": "c2", "side": "close", "state": "resting"}]
        last = "B"
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [work]
    sess["data"]["close_unsettled"] = u
    await store.save(sess)
    clock.t = PLAN.close_deadline
    # what _close does at the deadline for a working_at_deadline work: book what dropped
    await r._settle_close(sess, work, "final")
    mid = await store.get_session(KEY, DAY)
    print("after 1st", mid["status"], mid["realized_pnl"], mid["data"].get("open_qty"),
          mid["data"].get("close_booked"))
    assert mid["data"]["open_qty"] == 1
    o = broker.orders[last]
    o.update(status="filled", filled_qty=str(o["qty"]), filled_avg_price="0.3",
             legs=leg(0.4, 0.1))
    _fill(broker, s, l, 1)
    r2 = make(clock, feed, broker, max_contracts=2)       # a fresh worker (restart-safe)
    await run_until(r2, clock, PLAN.close + timedelta(minutes=30), max_steps=4000)
    end = await store.get_session(KEY, DAY)
    tr = [(t.side, t.quantity, t.exit_price, t.pnl, t.status) for t in await trades()]
    print("END", variant, end["status"], "|", end["reason"], "| pnl", end["realized_pnl"],
          "| open_qty", end["data"].get("open_qty"), "| U", end["data"].get("close_unsettled"))
    print("trades", tr)
    print("alerts", *r2.alerts, sep="\n  ")
    print("journal", *[j for j in r2.journal if "retrying" not in j][-8:], sep="\n  ")
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert all(t[4] == "closed" for t in tr)
    assert end["realized_pnl"] == pytest.approx(sum(t[3] or 0 for t in tr))


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["same_order", "reprice_A_B"])
async def test_r3_c4_watcher_partial_then_rest_same_worker_to_1630(variant):
    clock, feed, broker, r, sess, s, l = await _two_open()
    leg = lambda sp, lp: [{"symbol": s, "filled_avg_price": str(sp)},
                          {"symbol": l, "filled_avg_price": str(lp)}]
    if variant == "same_order":
        broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.3,
                              "opening": False, "s": s, "l": l, "filled_qty": "1",
                              "filled_avg_price": "0.3", "legs": leg(0.4, 0.1)}
        work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "W",
                "order_ids": ["W"], "filled": 0, "fill_price": None, "leg_prices": {},
                "last_limit": 0.3}
        u = [{"id": "W", "ref": "c1", "side": "close", "state": "resting"}]
        last = "W"
    else:
        broker.orders["A"] = {"id": "A", "status": "canceled", "qty": 2, "price": 0.2,
                              "opening": False, "s": s, "l": l, "filled_qty": "1",
                              "filled_avg_price": "0.2", "legs": leg(0.3, 0.1)}
        broker.orders["B"] = {"id": "B", "status": "partially_filled", "qty": 1, "price": 0.3,
                              "opening": False, "s": s, "l": l, "filled_qty": "0", "legs": []}
        work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "B",
                "order_ids": ["A", "B"], "filled": 1, "fill_price": 0.2,
                "leg_prices": {s: 0.3, l: 0.1}, "last_limit": 0.3}
        u = [{"id": "B", "ref": "c2", "side": "close", "state": "resting"}]
        last = "B"
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [work]
    sess["data"]["close_unsettled"] = u
    sess["data"]["last_resort"] = {"at": "x", "kept_resting": True}
    await store.save(sess)
    clock.t = PLAN.close_deadline
    await r._settle_close(sess, work, "final")
    o = broker.orders[last]
    o.update(status="filled", filled_qty=str(o["qty"]), filled_avg_price="0.3",
             legs=leg(0.4, 0.1))
    _fill(broker, s, l, 1)
    sends0 = len([x for x in broker.submits if not x["opening"]])
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    mid = await store.get_session(KEY, DAY)
    print("15:55:15", variant, mid["status"], mid["realized_pnl"], mid["data"].get("open_qty"))
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=4000)
    end = await store.get_session(KEY, DAY)
    tr = [(t.side, t.quantity, t.exit_price, t.pnl, t.status) for t in await trades()]
    print("END4", variant, end["status"], "|", end["reason"], "| pnl", end["realized_pnl"],
          "| open_qty", end["data"].get("open_qty"), "| new close sends",
          len([x for x in broker.submits if not x["opening"]]) - sends0)
    print("trades4", tr)
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert all(t[4] == "closed" for t in tr)
    assert end["realized_pnl"] == pytest.approx(sum(t[3] or 0 for t in tr))
    assert len([x for x in broker.submits if not x["opening"]]) == sends0   # no new close
    print("alerts4", r.alerts)
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert all(t[2] is not None for t in tr), tr          # every contract priced



# --- round-3 nits ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r27_the_working_order_is_recorded_with_its_booked_quantity():
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.3,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3",
                          "legs": [{"symbol": s, "filled_avg_price": "0.4"},
                                   {"symbol": l, "filled_avg_price": "0.1"}]}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [{"stage": "final", "status": "working_at_deadline",
                               "working_order_id": "W", "order_ids": ["W"], "filled": 0,
                               "fill_price": None, "leg_prices": {}, "last_limit": 0.3}]
    await store.save(sess)
    clock.t = PLAN.close_deadline + timedelta(seconds=30)
    await r._watch_once(PLAN, sess, clock.now())
    assert (await store.get_session(KEY, DAY))["data"]["close_booked"] == {"W": 1}


@pytest.mark.asyncio
async def test_r10_the_refresh_takes_the_stored_open_qty():
    clock, feed, broker, r, sess, s, l = await _two_open()
    stale = await store.get_session(KEY, DAY)
    stored = await store.get_session(KEY, DAY)
    stored["data"]["open_qty"] = 1
    stored["data"]["close_unsettled"] = [{"id": "zz", "ref": None, "side": "close",
                                          "state": "resting"}]
    await store.save(stored)
    broker.orders["zz"] = {"id": "zz", "status": "new", "qty": 1, "price": 0.3, "opening": False,
                           "s": s, "l": l, "filled_qty": "0", "legs": []}
    await r._resolve_close_unsettled(stale)
    assert stale["data"]["open_qty"] == 1


@pytest.mark.asyncio
async def test_r18_the_exit_price_is_written_in_the_bookings_transaction():
    """A cancel right after the booking's commit (before any later save): the stored day is
    already closed with its exit price."""
    from tests.test_qqq_close_hardening_kill import _filled_close_setup
    clock, feed, broker = await _filled_close_setup()
    real = store.close_legs_and_save

    class _S:
        def __getattr__(self, n):
            return getattr(store, n)

        async def close_legs_and_save(self, *a, **kw):
            out = await real(*a, **kw)
            raise asyncio.CancelledError                       # right after the commit
    w = make(clock, feed, broker)
    w.store = _S()
    with pytest.raises(asyncio.CancelledError):
        await w.after_kill_reconcile(DAY)
    row = await store.get_session(KEY, DAY)
    assert row["status"] == "closed" and row["data"]["exit_debit"] == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_r21_r23_r25_the_after_close_booking_alert_once_after_the_delay_log_per_minute():
    from app.strategies.qqq_credit_spread.runner import WATCH_ALERT_AFTER
    from tests.test_qqq_close_hardening_review_cr188_r2 import Bad
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Bad(feed, landed="filled", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=3, seconds=50), max_steps=8000)
    broker.lookup, broker.bad = "found", True
    n0, j0 = len(r.alerts), len(r.journal)
    start = PLAN.close + timedelta(minutes=4)
    await run_until(r, clock, start + timedelta(seconds=WATCH_ALERT_AFTER - 30), max_steps=4000)
    assert not [a for a in r.alerts[n0:] if "can't be booked after the close" in a]     # R23
    await run_until(r, clock, start + timedelta(minutes=10), max_steps=4000)
    assert len([a for a in r.alerts[n0:] if "can't be booked after the close" in a]) == 1  # R21
    waits = [j for j in r.journal[j0:] if "after-close close booking waits" in j]
    assert 8 <= len(waits) <= 12                                                       # R25


@pytest.mark.asyncio
async def test_r3_the_resolver_books_the_rest_of_a_close_booked_in_part():
    """Directly: W booked 1 of 2 (close_booked {W: 1}); W has filled 2 and the ledger is
    flat - the resolver itself books the second contract, at W's price, and closes."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "filled", "qty": 2, "price": 0.3,
                          "opening": False, "s": s, "l": l, "filled_qty": "2",
                          "filled_avg_price": "0.3",
                          "legs": [{"symbol": s, "filled_avg_price": "0.4"},
                                   {"symbol": l, "filled_avg_price": "0.1"}]}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "W",
            "order_ids": ["W"], "filled": 1, "fill_price": 0.3,
            "leg_prices": {s: 0.4, l: 0.1}, "last_limit": 0.3, "filled_by": {"W": 1}}
    sess["data"]["closes"] = [work]
    await store.save(sess)
    clock.t = PLAN.close_deadline
    await r._settle_close(sess, work, "final")                  # 1 of 2 booked
    assert (await store.get_session(KEY, DAY))["data"]["close_booked"] == {"W": 1}
    _fill(broker, s, l, 1)                                       # the rest fills: flat
    sess = await store.get_session(KEY, DAY)
    sess["data"]["close_unsettled"] = [{"id": "W", "ref": None, "side": "close",
                                        "state": "resting"}]
    await store.save(sess)
    state, _ = await r._resolve_close_unsettled(await store.get_session(KEY, DAY))
    end = await store.get_session(KEY, DAY)
    assert state == "done" and end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert end["data"]["close_booked"] == {"W": 2}
    tr = [(t.pnl, t.status) for t in await trades()]
    assert all(t[1] == "closed" for t in tr)
    assert end["realized_pnl"] == pytest.approx(sum(p for p, _ in tr))
