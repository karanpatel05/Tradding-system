"""PR B1 review regression (sendpath): a close's partial fill on a re-price cancel, then the
replacement's reply lost and its resend rejected (E8b) - lookup missing / error. The partial
is booked at its own price; with the replacement unknown no new close goes out (I4)."""
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class _P(FakeBroker):
    def __init__(self, feed, lookup):
        super().__init__(feed)
        self.lookup = lookup
        self.first_close = None
        self.k = 0
        self.lost_ref = None
        self.close_submits = []

    async def new_ref(self, opening, qty):
        self.k += 1
        return f"r{self.k}"

    def _maybe_fill(self, o):
        if o["id"] == self.first_close:
            return                       # rests, never fills by itself
        super()._maybe_fill(o)

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        if oid == self.first_close and o["status"] == "new":
            # partial: 1 of 2 filled at 0.26 during the cancel
            o.update(status="canceled", filled_qty="1", filled_avg_price="0.26",
                     legs=[{"symbol": o["s"], "filled_avg_price": "0.46"},
                           {"symbol": o["l"], "filled_avg_price": "0.20"}])
            self.net[o["s"]] += 1
            self.net[o["l"]] -= 1
            self.cancels.append(oid)
            return dict(o)
        return await super().cancel_confirmed(oid, wait, step)

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        ref = kw.get("ref")
        if not opening:
            self.close_submits.append((qty, round(price, 2), ref))
            if self.first_close is None:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.first_close = out["order_id"]
                self.feed.quotes[SHORT] = {"bid": .45, "ask": .49, "mid": .47}   # mid moves
                return {**out, "ref": ref}
            if self.lost_ref is None:          # the replacement: reply lost, never landed
                self.lost_ref = ref
                return {"transmitted": False, "unknown_state": True, "ref": ref,
                        "detail": "Alpaca HTTP 502; order state unknown"}
            if ref == self.lost_ref:          # same-ref resend: a real 4xx
                return {"transmitted": False, "http_status": 403, "ref": ref,
                        "detail": "rejected by Alpaca: forbidden"}
        out = await super().submit_spread(s, l, qty, price, opening)
        return {**out, "ref": ref} if ref else out

    async def order_by_ref(self, ref):
        if self.lookup == "error":
            return "error", None
        return "missing", None


async def _day(lookup):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _P(feed, lookup)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    s0 = await store.get_session(KEY, DAY)
    assert s0["status"] == "open" and s0["data"]["open_qty"] == 2, s0
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=6000)
    return broker, r, await store.get_session(KEY, DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["missing", "error"])
async def test_partial_then_lost_replacement(lookup):
    broker, r, sess = await _day(lookup)
    d = sess["data"]
    print("\nLOOKUP", lookup)
    print("status", sess["status"], "reason", sess.get("reason"))
    print("open_qty", d.get("open_qty"), "realized", sess.get("realized_pnl"))
    print("net", broker.net)
    print("close_submits", broker.close_submits)
    print("closes", [(c.get("status"), c.get("order_ids"), c.get("filled"),
                      c.get("fill_price")) for c in d.get("closes") or []])
    print("close_unsettled", d.get("close_unsettled"))
    print("alerts", r.alerts)
    print("trades", [(t.symbol, t.side, t.status, t.quantity if hasattr(t, 'quantity') else None,
                      getattr(t, 'exit_price', None)) for t in await trades()])
    # The 1 contract that filled at 0.26 should be booked at its own price; the other
    # one must still be closed (or at least re-attempted).
    assert not any("no fill price is known" in a for a in r.alerts), r.alerts
    partial = [c for c in d["closes"] if c.get("fill_price") == pytest.approx(0.26)]
    assert partial and partial[0]["order_ids"][0] in d.get("close_booked", [])   # booked
    if lookup == "missing":                          # nothing landed: the rest re-closed
        assert sess["status"] == "closed", (sess["status"], sess.get("reason"))
    else:                                            # r3 may be live: no second close (I4)
        assert d["open_qty"] == 1                    # only the partial booked, own price
        assert sess["realized_pnl"] == pytest.approx((0.25 - 0.26) * 100, abs=0.01)
        assert sess["status"] in ("open", "closing", "error")
        assert d.get("close_unsettled") and sum("UNKNOWN (ref r3)" in a for a in r.alerts) == 1
