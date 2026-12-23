"""PR B1 review regression (scenarios): a partial fill then a lost re-price, a resting close
cancelled outside the runner is re-sent (never a stale "resting"), a fill revealed by the
last resort's cancel is booked once, and Alpaca's liquidation during an unknown close."""
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401

LIVE = ("new", "partially_filled", "pending_cancel")


class _P(FakeBroker):
    """First close order: fills 1 of 2 and rests (partially_filled); the mid then moves,
    so the runner re-prices: cancel-confirm (1 filled) and a resend whose reply is lost.
    lookup: what order_by_ref says for the lost ref ("missing" / "error")."""

    def __init__(self, feed, *, lookup="missing"):
        super().__init__(feed)
        self.lookup = lookup
        self.first_close = None
        self.lost_ref = None
        self.k = 0
        self.close_sends = []

    async def new_ref(self, opening, qty):
        self.k += 1
        return f"r{self.k}"

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if not opening:
            if self.first_close is not None and not getattr(self, "lost_done", False):
                self.lost_done = True
                self.lost_ref = kw.get("ref") or "main-ref"
                return {"transmitted": False, "unknown_state": True, "ref": self.lost_ref,
                        "detail": "Alpaca HTTP 502; order state unknown"}
            if kw.get("ref") is not None and kw.get("ref") == self.lost_ref:
                return {"transmitted": False, "unknown_state": True, "ref": self.lost_ref,
                        "detail": "Alpaca HTTP 503; order state unknown"}
            self.close_sends.append((self.feed.clock.now().strftime("%H:%M:%S"), qty, price))
        out = await super().submit_spread(s, l, qty, price, opening)
        if not opening and self.first_close is None:
            self.first_close = out["order_id"]
        return out

    def _maybe_fill(self, o):
        if o["id"] == self.first_close:
            if o["status"] == "new":
                o.update(status="partially_filled", filled_qty="1", filled_avg_price="0.30",
                         legs=[{"symbol": o["s"], "filled_avg_price": "0.5"},
                               {"symbol": o["l"], "filled_avg_price": "0.2"}])
                self.net[o["s"]] += 1
                self.net[o["l"]] -= 1
                # the mid moves 2c: the runner re-prices
                self.feed.quotes[SHORT] = {"bid": .46, "ask": .50, "mid": .48}
            return
        super()._maybe_fill(o)

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if o["status"] in LIVE:
            self._maybe_fill(o)
            o["status"] = "canceled"
        return dict(o)

    async def order_by_ref(self, ref):
        if ref == self.lost_ref:
            return (self.lookup, None)
        return "missing", None

    async def working_orders(self, symbols):
        return [dict(o) for o in self.orders.values()
                if o["status"] in LIVE and {o["s"], o["l"]} & symbols]


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["missing", "error_then_missing"])
async def test_partial_fill_then_lost_reprice(lookup):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _P(feed, lookup="missing" if lookup == "missing" else "error")
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 2, sess
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=6), max_steps=4000)
    if lookup != "missing":
        broker.lookup = "missing"
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    d = sess["data"]
    info = {"status": sess["status"], "reason": sess["reason"], "pnl": sess["realized_pnl"],
            "open_qty": d.get("open_qty"), "net": broker.net,
            "close_sends": broker.close_sends, "cu": d.get("close_unsettled"),
            "closes": [{k: c.get(k) for k in ("status", "filled", "fill_price", "order_ids",
                                              "working_order_id")} for c in d.get("closes", [])],
            "alerts": r.alerts}
    print("PARTIAL OBSERVED", info)
    # Required: the 1 filled contract booked at its own fill, the other one closed.
    assert broker.net == {SHORT: 0, LONG: 0}, info
    assert sess["status"] == "closed", info


class _NoFill(FakeBroker):
    """Closes never fill (they rest); new_ref for B1's tracking."""
    k = 0

    async def new_ref(self, opening, qty):
        self.k += 1
        return f"r{self.k}"

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        return await super().submit_spread(s, l, qty, price, opening)

    def _maybe_fill(self, o):
        if not o["opening"] and not getattr(self, "fill_closes", False):
            return
        super()._maybe_fill(o)


@pytest.mark.asyncio
async def test_resting_close_killed_outside_is_resent():
    """The 15:55 last-resort close rests; at 15:56:30 it is cancelled outside the runner
    (the user in Alpaca's UI, or Alpaca). Required (main's behaviour): with nothing
    working the runner re-sends the close."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _NoFill(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=90), max_steps=4000)
    live = [o for o in broker.orders.values() if not o["opening"] and o["status"] == "new"]
    assert len(live) == 1, broker.orders
    n_before = len([o for o in broker.orders.values() if not o["opening"]])
    live[0]["status"] = "canceled"                       # killed outside the runner
    await run_until(r, clock, PLAN.close - timedelta(seconds=40), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    closes = [o for o in broker.orders.values() if not o["opening"]]
    info = {"n_before": n_before, "n_after": len(closes),
            "live": [o["id"] for o in closes if o["status"] == "new"],
            "cu": sess["data"].get("close_unsettled"), "status": sess["status"]}
    print("KILLED-OUTSIDE OBSERVED", info)
    assert len(closes) > n_before, info                  # re-sent


class _FillOnCancel(_NoFill):
    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        if not o["opening"] and o["status"] == "new":
            self.fill_closes = True
            self._maybe_fill(o)
            self.fill_closes = False
        return await super().cancel_confirmed(oid, wait, step)


@pytest.mark.asyncio
async def test_last_resort_cancel_reveals_fill_then_after_close():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _FillOnCancel(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    s1 = await store.get_session(KEY, DAY)
    j1 = len(r.journal)
    await run_until(r, clock, PLAN.close + timedelta(minutes=7), max_steps=4000)
    s2 = await store.get_session(KEY, DAY)
    print("FILL-ON-CANCEL OBSERVED", s1["status"], s1["realized_pnl"], s1["reason"],
          s1["data"].get("close_unsettled"), "->", s2["status"], s2["realized_pnl"],
          s2["reason"], s2["data"].get("close_unsettled"),
          [c.get("status") for c in s2["data"]["closes"]], r.journal[j1:], r.alerts)
    assert s1["status"] == "closed"
    assert s2["data"]["closes"] == s1["data"]["closes"]


@pytest.mark.asyncio
async def test_liquidation_during_unknown_close():
    from tests.test_qqq_close_hardening_lost_reply import _C
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed=None, lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    broker.liquidate(qty=1, at="2026-11-23T20:56:00Z")
    await run_until(r, clock, PLAN.close + timedelta(minutes=7), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    print("LIQ OBSERVED", sess["status"], sess["realized_pnl"], sess["reason"],
          sess["data"].get("close_unsettled"), r.alerts)
    assert sess["status"] == "closed"
