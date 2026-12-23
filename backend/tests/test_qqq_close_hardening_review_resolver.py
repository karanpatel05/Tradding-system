"""PR B1 review regression (resolver): a partial fill before a lost replacement is booked
and the rest re-closed; a terminal partial is booked once, with no false unpriced alert."""
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class P(FakeBroker):
    def __init__(self, feed, lookup="missing"):
        super().__init__(feed)
        self.hold = False
        self.lookup = lookup
        self.first_close = None
        self.lost_ref = None
        self.close_submits = []
        self.k = 0

    async def new_ref(self, opening, qty):
        self.k += 1
        return f"r{self.k}"

    async def get_order(self, oid):
        if (self.first_close and self.hold
                and self.feed.clock.now() >= PLAN.final_close + timedelta(seconds=30)):
            self.feed.quotes[SHORT] = {"bid": .48, "ask": .52, "mid": .50}   # mid moves
        return await super().get_order(oid)

    def _maybe_fill(self, o):
        if self.hold and not o["opening"]:
            return
        super()._maybe_fill(o)

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if not opening and self.hold:
            self.close_submits.append((self.feed.clock.now(), qty, price))
            if self.first_close is not None and self.lost_ref is None:
                self.lost_ref = kw.get("ref")
                return {"transmitted": False, "unknown_state": True, "ref": kw.get("ref"),
                        "detail": "Alpaca HTTP 502; order state unknown"}
            if self.lost_ref is not None and kw.get("ref") == self.lost_ref:
                return {"transmitted": False, "unknown_state": True, "ref": kw.get("ref"),
                        "detail": "Alpaca HTTP 503; order state unknown"}
            out = await super().submit_spread(s, l, qty, price, opening)
            if self.first_close is None:
                self.first_close = out["order_id"]
            return out
        if not opening:
            self.close_submits.append((self.feed.clock.now(), qty, price))
        return await super().submit_spread(s, l, qty, price, opening)

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        if oid == self.first_close and o["status"] == "new":
            # one of two filled before the cancel took: 0.30 / 0.10 -> 0.20 debit
            o.update(status="canceled", filled_qty="1", filled_avg_price="0.2",
                     legs=[{"symbol": o["s"], "filled_avg_price": "0.3"},
                           {"symbol": o["l"], "filled_avg_price": "0.1"}])
            self.net[o["s"]] += 1
            self.net[o["l"]] -= 1
            self.cancels.append(oid)
            return dict(o)
        return await super().cancel_confirmed(oid, wait, step)

    async def order_by_ref(self, ref):
        if ref == self.lost_ref:
            if self.lookup == "error":
                return "error", None
            return "missing", None
        return "missing", None


async def _run(lookup):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = P(feed, lookup=lookup)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    print("before close", sess["status"], sess["data"].get("open_qty"), broker.net)
    broker.hold = True
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    if lookup == "error":
        broker.lookup = "missing"       # the lookup recovers
    broker.hold = False                 # closes fill normally from here on
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    print("status", sess["status"], "|", sess["reason"])
    print("open_qty", sess["data"].get("open_qty"), "net", broker.net,
          "pnl", sess["realized_pnl"])
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("fill_price"))
                     for c in sess["data"].get("closes") or []])
    print("close_unsettled", sess["data"].get("close_unsettled"))
    print("close submits", [(t.strftime("%H:%M:%S"), q, p) for t, q, p in broker.close_submits])
    print("alerts", *r.alerts, sep="\n  ")
    return sess, broker, r


@pytest.mark.asyncio
async def test_partial_then_not_landed():
    sess, broker, r = await _run("missing")
    # Expected: partial (1 @ 0.20) booked, the remaining contract re-closed.
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0, broker.net
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_partial_then_unknown_then_recovers():
    sess, broker, r = await _run("error")
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0, broker.net
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


class Q(FakeBroker):
    """The 15:50 close A (qty 2) rests unfilled; after 15:55:05 Alpaca cancels it with
    1 of 2 filled (0.30/0.10 = 0.20 debit)."""
    def __init__(self, feed):
        super().__init__(feed)
        self.hold, self.A, self.done = False, None, False

    async def new_ref(self, opening, qty):
        self.k = getattr(self, "k", 0) + 1
        return f"r{self.k}"

    def _maybe_fill(self, o):
        if self.hold and not o["opening"]:
            return
        super()._maybe_fill(o)

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        out = await super().submit_spread(s, l, qty, price, opening)
        if not opening and self.A is None and out.get("transmitted"):
            self.A = out["order_id"]
        return out

    async def leg_quantities(self, s, l):
        if (self.A and not self.done and self.orders[self.A]["status"] == "new"
                and self.feed.clock.now() >= PLAN.close_deadline):
            self.done = True
            o = self.orders[self.A]
            o.update(status="canceled", filled_qty="1", filled_avg_price="0.2",
                     legs=[{"symbol": o["s"], "filled_avg_price": "0.3"},
                           {"symbol": o["l"], "filled_avg_price": "0.1"}])
            self.net[o["s"]] += 1
            self.net[o["l"]] -= 1
            self.hold = False
        return await super().leg_quantities(s, l)


@pytest.mark.asyncio
async def test_partial_terminal_booked_by_resolver_then_false_unpriced_alert():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Q(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.hold = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    print("status", sess["status"], "|", sess["reason"], "pnl", sess["realized_pnl"],
          "net", broker.net)
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("fill_price"))
                     for c in sess["data"].get("closes") or []])
    print("alerts", *r.alerts, sep="\n  ")
    print("journal", *[j for j in r.journal if "retrying" not in j][-15:], sep="\n  ")
    for t in await trades():
        print("trade", t.side, t.quantity, t.entry_price, t.exit_price, t.pnl, t.status)
    assert not any("no fill price is known" in a for a in r.alerts), r.alerts
