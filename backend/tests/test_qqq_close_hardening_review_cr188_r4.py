"""PR B1 regression (CODE REVIEWER on #188, round 4): a close order booked in part, then
filled more at a DIFFERENT price - Alpaca's averages are cumulative, so the new part is
priced as the delta (n x avg_now - b x avg_booked) / (n - b), whether the watcher, the
resolver after a restart or the last resort books it (p1-p4); the working order's partial
is recorded at the 15:55 deadline, so it is booked at its own fill and never left
"unbooked" with the spread riding to expiry (p5, p6). Plus M4 and M18."""
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, store, trades, make, run_until)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401
from tests.test_qqq_close_hardening_review_cr188_r3 import _two_open, _fill


def legs(s, l, sp, lp):
    return [{"symbol": s, "filled_avg_price": str(sp)}, {"symbol": l, "filled_avg_price": str(lp)}]


async def _dump(tag):
    sess = await store.get_session(KEY, DAY)
    tr = [(t.side, t.quantity, t.entry_price, t.exit_price, t.pnl, t.status) for t in await trades()]
    print(tag, sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| open", sess["data"].get("open_qty"), "| booked", sess["data"].get("close_booked"))
    print("  trades", tr)
    return sess, tr


def _short_exit(tr):
    # the short leg record is the one bought back (side sell at entry)
    return [t for t in tr if t[0] == "sell"][0][3]


@pytest.mark.asyncio
async def test_p1_watcher_same_order_two_prices():
    """W (2) fills 1 @ short 0.40/long 0.10 (0.30), booked; then the 2nd @ short 0.60/long
    0.10 (0.50): Alpaca shows W filled 2, avg 0.40, short leg avg 0.50. Truth: short leg
    blended exit 0.50, total exit debit 0.80."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.5,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [{"stage": "final", "status": "working_at_deadline",
                               "working_order_id": "W", "order_ids": ["W"], "filled": 0,
                               "fill_price": None, "leg_prices": {}, "last_limit": 0.5}]
    sess["data"]["last_resort"] = {"at": "x", "kept_resting": True}
    await store.save(sess)
    clock.t = PLAN.close_deadline + timedelta(seconds=30)
    await r._watch_once(PLAN, sess, clock.now())
    await _dump("after 1st")
    broker.orders["W"].update(status="filled", filled_qty="2", filled_avg_price="0.4",
                              legs=legs(s, l, 0.5, 0.1))
    _fill(broker, s, l, 1)
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    end, tr = await _dump("after 2nd")
    r2 = make(clock, feed, broker, max_contracts=2)
    await run_until(r2, clock, PLAN.close + timedelta(minutes=30), max_steps=4000)
    end2, tr2 = await _dump("after restart")
    assert end2["realized_pnl"] == end["realized_pnl"]
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert _short_exit(tr) == pytest.approx(0.50), tr


@pytest.mark.asyncio
async def test_p2_restart_resolver_same_order_two_prices():
    """Booked 1 of W @ 0.30 (close_booked {W:1}), restart, W filled 2 avg 0.40: the resolver
    books the 2nd contract. Truth: the 2nd at 0.50 (short 0.60)."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.5,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "W",
            "order_ids": ["W"], "filled": 1, "fill_price": 0.3,
            "leg_prices": {s: 0.4, l: 0.1}, "last_limit": 0.5, "filled_by": {"W": 1}}
    sess["data"]["closes"] = [work]
    sess["data"]["close_unsettled"] = [{"id": "W", "ref": None, "side": "close",
                                        "state": "resting"}]
    await store.save(sess)
    clock.t = PLAN.close_deadline
    await r._settle_close(sess, work, "final")
    await _dump("after 1st")
    broker.orders["W"].update(status="filled", filled_qty="2", filled_avg_price="0.4",
                              legs=legs(s, l, 0.5, 0.1))
    _fill(broker, s, l, 1)
    r2 = make(clock, feed, broker, max_contracts=2)
    await run_until(r2, clock, PLAN.close + timedelta(minutes=30), max_steps=4000)
    end, tr = await _dump("after restart")
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert end["data"]["close_booked"].get("W") == 2
    assert _short_exit(tr) == pytest.approx(0.50), tr


@pytest.mark.asyncio
async def test_p3_reprice_A_B_two_prices():
    """A (2) cancelled with 1 filled @ 0.20 (short 0.30), booked at 15:55; B (1) fills
    later @ 0.50 (short 0.60). Truth: short exit blended 0.45."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["A"] = {"id": "A", "status": "canceled", "qty": 2, "price": 0.2,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.2", "legs": legs(s, l, 0.3, 0.1)}
    broker.orders["B"] = {"id": "B", "status": "new", "qty": 1, "price": 0.5,
                          "opening": False, "s": s, "l": l, "filled_qty": "0", "legs": []}
    work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "B",
            "order_ids": ["A", "B"], "filled": 1, "fill_price": 0.2,
            "leg_prices": {s: 0.3, l: 0.1}, "last_limit": 0.5, "filled_by": {"A": 1}}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [work]
    sess["data"]["last_resort"] = {"at": "x", "kept_resting": True}
    await store.save(sess)
    clock.t = PLAN.close_deadline
    await r._settle_close(sess, work, "final")
    await _dump("after A")
    broker.orders["B"].update(status="filled", filled_qty="1", filled_avg_price="0.5",
                              legs=legs(s, l, 0.6, 0.1))
    _fill(broker, s, l, 1)
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    end, tr = await _dump("after B")
    r2 = make(clock, feed, broker, max_contracts=2)
    await run_until(r2, clock, PLAN.close + timedelta(minutes=30), max_steps=4000)
    end2, _ = await _dump("after restart")
    assert end2["realized_pnl"] == end["realized_pnl"]
    assert end["status"] == "closed" and end["data"]["close_booked"] == {"A": 1, "B": 1}
    assert _short_exit(tr) == pytest.approx(0.45), tr


@pytest.mark.asyncio
async def test_p4_last_resort_cancels_W_with_rest_filled_two_prices():
    """W booked 1 @ 0.30 by the watcher; then W fills the 2nd @ 0.50 and the last resort's
    cancel_confirmed returns it filled 2 (avg 0.40)."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.5,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [{"stage": "final", "status": "working_at_deadline",
                               "working_order_id": "W", "order_ids": ["W"], "filled": 0,
                               "fill_price": None, "leg_prices": {}, "last_limit": 0.5}]
    await store.save(sess)
    clock.t = PLAN.close_deadline - timedelta(seconds=30)
    await r._watch_once(PLAN, sess, clock.now())
    await _dump("after 1st")
    broker.orders["W"].update(status="filled", filled_qty="2", filled_avg_price="0.4",
                              legs=legs(s, l, 0.5, 0.1))
    _fill(broker, s, l, 1)
    clock.t = PLAN.close_deadline + timedelta(seconds=1)
    await r._last_resort(PLAN, sess, clock.now())
    end, tr = await _dump("after last resort")
    assert end["status"] == "closed" and end["data"]["open_qty"] == 0
    assert _short_exit(tr) == pytest.approx(0.50), tr


from tests.test_qqq_spread_runner import FakeBroker, FakeClock, FakeFeed, day_bars, SHORT, LONG


class PB(FakeBroker):
    """The 15:50 close W (qty 2) fills 1 of 2 and rests (partially_filled = working);
    a cancel ends it canceled with its 1 fill. Later closes fill normally."""

    def __init__(self, feed):
        super().__init__(feed)
        self.W = None
        self.hold = False

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        out = await super().submit_spread(s, l, qty, price, opening)
        if not opening and out.get("transmitted") and self.W is None:
            self.W = out["order_id"]
        return out

    auto = False

    def _maybe_fill(self, o):
        if self.hold and o["id"] == self.W:
            if (self.auto and o["status"] == "new"
                    and self.feed.clock.now() >= PLAN.final_close + timedelta(seconds=60)):
                self.part()
            return
        super()._maybe_fill(o)

    def part(self):
        o = self.orders[self.W]
        o.update(status="partially_filled", filled_qty="1", filled_avg_price="0.3",
                 legs=legs(o["s"], o["l"], 0.4, 0.1))
        self.net[o["s"]] += 1
        self.net[o["l"]] -= 1

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        if o["status"] == "partially_filled":
            self.cancels.append(oid)
            o["status"] = "canceled"
            return dict(o)
        return await super().cancel_confirmed(oid, wait, step)

    async def working_orders(self, symbols):
        return [dict(o) for o in self.orders.values()
                if o["status"] in ("new", "partially_filled") and {o["s"], o["l"]} & symbols]


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_p5_partial_resting_at_1555_then_cancelled(restart):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = PB(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30), max_steps=4000)
    assert broker.W and broker.orders[broker.W]["status"] == "new", broker.orders
    broker.part()
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=4000)
    mid, _ = await _dump("15:55:01")
    if restart:
        r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=8000)
    end, tr = await _dump("END")
    print("U", end["data"].get("close_unsettled"))
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("filled_by")) for c in end["data"].get("closes") or []])
    print("orders", {k: (v["status"], v["qty"], v["filled_qty"]) for k, v in broker.orders.items() if not v["opening"]})
    print("net", broker.net)
    print("alerts", *r.alerts, sep="\n  ")
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0, broker.net
    assert end["status"] == "closed", (end["status"], end["reason"])


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_p6_partial_during_work_order_booked_at_1555(restart):
    """W fills 1 of 2 at 15:51 while _work_order polls it; _close's 15:55 settle books the
    ledger drop (W not recorded: still working). Then the last resort cancels W (1 filled)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = PB(feed)
    broker.auto = True
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=4000)
    mid, _ = await _dump("15:55:01")
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("filled_by")) for c in mid["data"].get("closes") or []])
    if restart:
        r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=8000)
    end, tr = await _dump("END")
    print("U", end["data"].get("close_unsettled"))
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("filled_by")) for c in end["data"].get("closes") or []])
    print("orders", {k: (v["status"], v["qty"], v["filled_qty"]) for k, v in broker.orders.items() if not v["opening"]})
    print("net", broker.net)
    print("alerts", *r.alerts, sep="\n  ")
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0, broker.net
    assert end["status"] == "closed", (end["status"], end["reason"])



@pytest.mark.asyncio
async def test_m4_a_smaller_filled_by_never_lowers_the_booked_quantity():
    clock, feed, broker, r, sess, s, l = await _two_open()
    _fill(broker, s, l, 2)                                      # flat: both closed
    sess["status"] = "closing"
    sess["data"]["close_booked"] = {"W": 2}
    await store.save(sess)
    sess = await store.get_session(KEY, DAY)
    work = {"stage": "final", "status": "filled", "order_ids": ["W"], "filled": 1,
            "fill_price": 0.3, "leg_prices": {s: 0.4, l: 0.1}, "last_limit": 0.3,
            "filled_by": {"W": 1}}
    await r._settle_close(sess, work, "final")
    assert (await store.get_session(KEY, DAY))["data"]["close_booked"]["W"] == 2


@pytest.mark.asyncio
async def test_m18_a_part_booked_close_on_a_lagging_ledger_stays_unbooked():
    """W booked 1 of 2; W has filled 2 but the ledger still shows the second open (it lags):
    after the resolver's settle the member stays (filled_unbooked), never dropped as booked."""
    clock, feed, broker, r, sess, s, l = await _two_open()
    broker.orders["W"] = {"id": "W", "status": "filled", "qty": 2, "price": 0.3,
                          "opening": False, "s": s, "l": l, "filled_qty": "2",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 1)                                      # the ledger counts only 1
    sess["status"] = "closing"
    sess["data"]["open_qty"] = 1
    sess["data"]["close_booked"] = {"W": 1}
    sess["data"]["close_unsettled"] = [{"id": "W", "ref": None, "side": "close",
                                        "state": "resting"}]
    await store.save(sess)
    state, _ = await r._resolve_close_unsettled(await store.get_session(KEY, DAY))
    end = await store.get_session(KEY, DAY)
    assert state == "unknown"
    assert end["data"]["close_unsettled"][0]["state"] == "filled_unbooked"
    assert end["data"]["close_booked"] == {"W": 1}
