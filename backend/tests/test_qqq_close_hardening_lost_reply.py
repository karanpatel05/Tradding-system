"""PR B (docs/qqq-close-hardening-table.md), hold_to_expiry OFF: a close whose POST reply
is lost (ref c1), then the ref lookup says filled / resting / missing / error - rows C1-C5,
I1, I4-429 and K1-runner. Each asserts the required behaviour of ARCHITECT's state
machine (I1: an error is never "missing"; I4: never two closes that could both fill).
Built from the 12-22 survey probes."""
from datetime import timedelta

import pytest

from app.broker import alpaca_client as ac
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

LIVE = ("new", "partially_filled", "pending_cancel")


class _C(FakeBroker):
    """landed: None (POST never landed) / "resting" (c1 rests, never fills) / "filled".
    lookup: order_by_ref result "found" / "missing" / "error".
    resend: what a same-ref resend of c1 gets: "5xx" (still unknown) or "429".
    listed: whether the open-orders listing shows c1."""

    def __init__(self, feed, *, landed=None, lookup="found", resend="5xx", listed=True):
        super().__init__(feed)
        self.landed, self.lookup, self.resend, self.listed = landed, lookup, resend, listed
        self.armed, self.lost_done, self.lost = False, False, None
        self.lookups, self.resends, self.violations, self.close_sends = [], [], [], []

    def _live_closes(self):
        return [o["id"] for o in self.orders.values()
                if not o["opening"] and o["status"] in LIVE]

    async def new_ref(self, opening, qty):
        """Like the real broker: the order-store ref before the POST (P5)."""
        self.k = getattr(self, "k", 0) + 1
        return "c1" if (not opening and self.armed and not self.lost_done) else f"n{self.k}"

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        ref = kw.get("ref")
        if not opening and self.armed and not self.lost_done:
            self.lost_done = True
            if self.landed:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.lost = out["order_id"]
                o = self.orders[self.lost]
                o["client_order_id"] = ac.tag("c1")
                if self.landed == "filled":
                    o.update(status="filled", filled_qty=str(qty),
                             filled_avg_price=str(0.30),
                             legs=[{"symbol": s, "filled_avg_price": "0.5"},
                                   {"symbol": l, "filled_avg_price": "0.2"}])
                    self.net[s] += qty
                    self.net[l] -= qty
            return {"transmitted": False, "unknown_state": True, "ref": "c1",
                    "detail": "Alpaca HTTP 502; order state unknown, ref c1"}
        if not opening and ref == "c1":
            self.resends.append(self.feed.clock.now())
            if self.resend == "429":
                return {"transmitted": False, "http_status": 429, "ref": "c1",
                        "detail": "rejected by Alpaca: rate limited"}
            return {"transmitted": False, "unknown_state": True, "ref": "c1",
                    "detail": "Alpaca HTTP 503; order state unknown, ref c1"}
        if not opening:
            live = self._live_closes()
            if live:                                     # I4: a close that could fill
                self.violations.append((self.feed.clock.now().strftime("%H:%M:%S"), live))
            if self.lost_done and self.lookup == "error" and self.lost is None:
                pass
            self.close_sends.append(self.feed.clock.now())
        return await super().submit_spread(s, l, qty, price, opening)

    def _maybe_fill(self, o):
        if o["id"] == self.lost and self.landed == "resting":
            return                                       # c1 rests at its limit
        super()._maybe_fill(o)

    async def order_by_ref(self, ref):
        self.lookups.append((ref, self.feed.clock.now().strftime("%H:%M:%S")))
        if self.lookup == "error":
            return "error", None
        if self.lookup == "found" and self.lost and ref == "c1":
            return "found", dict(self.orders[self.lost])
        return "missing", None

    async def working_orders(self, symbols):
        out = await super().working_orders(symbols)
        if not self.listed:
            out = [o for o in out if o["id"] != self.lost]
        return out


async def _day(**kw):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, **kw)
    r = make(clock, feed, broker)                        # hold_to_expiry=False
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    broker.armed = True                                  # the next close's reply is lost
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=4000)
    return clock, feed, broker, r, await store.get_session(KEY, DAY)


def _closes(broker):
    return [o for o in broker.orders.values() if not o["opening"]]


@pytest.mark.asyncio
async def test_c1_lost_reply_lookup_filled_books_its_own_fill():
    clock, feed, broker, r, sess = await _day(landed="filled", lookup="found")
    assert broker.violations == []                                  # I4
    assert len(_closes(broker)) == 1, [o["id"] for o in _closes(broker)]
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert sess["data"]["exit_debit"] == pytest.approx(0.30)       # its own fill (I6/I8)
    assert sess["realized_pnl"] == pytest.approx((0.25 - 0.30) * 100, abs=0.01)
    assert broker.lost in (sess["data"]["closes"][-1].get("order_ids") or [])


@pytest.mark.asyncio
async def test_c2_lost_reply_lookup_resting_is_managed_never_two_closes():
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="found")
    assert broker.violations == [], broker.violations               # I4
    assert broker.orders[broker.lost]["status"] != "new"            # managed: not left
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_c3_lost_reply_lookup_missing_sends_the_close_again():
    clock, feed, broker, r, sess = await _day(landed=None, lookup="missing")
    assert broker.violations == []
    assert len(broker.close_sends) >= 1                             # sent again
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_c4_lost_reply_lookup_error_sends_no_new_close():
    """c1 landed and rests, the listing does not show it (truly unknown), the lookup
    errors: no new close while c1 is in U (I4); I1: the ref is kept."""
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="error", listed=False)
    info = {"close_sends": [t.strftime("%H:%M:%S") for t in broker.close_sends],
            "violations": broker.violations, "lookups": broker.lookups,
            "c1": broker.orders[broker.lost]["status"], "status": sess["status"],
            "alerts": r.alerts}
    print("C4 OBSERVED", info)
    assert broker.close_sends == [], info                           # I4
    assert broker.violations == [], info
    assert sum("UNKNOWN" in a for a in r.alerts) == 1, info          # once (I10)
    assert not any("REJECTED" in a or "left working" in a for a in r.alerts), info
    assert sess["data"].get("close_unsettled"), info                # still tracked (I1)
    assert sess["realized_pnl"] is None and "exit_debit" not in sess["data"]   # no guess


@pytest.mark.asyncio
async def test_i1_a_lookup_error_keeps_the_close_ref_and_retries_backing_off():
    clock, feed, broker, r, sess = await _day(landed=None, lookup="error", listed=False)
    d = sess["data"]
    print("C4/I1 OBSERVED unsettled", d.get("unsettled"), "closes",
          [{k: c.get(k) for k in ("status", "detail", "order_ids")} for c in d.get("closes", [])],
          "close_sends", [t.strftime("%H:%M:%S") for t in broker.close_sends],
          "lookups", broker.lookups)
    kept = [m for m in d.get("close_unsettled") or [] if m.get("ref") == "c1"]
    assert kept and kept[0]["state"] == "unknown", d.get("close_unsettled")   # I1
    assert not any(m.get("ref") == "c1" for m in d.get("unsettled") or [])    # not an entry
    assert 2 <= len(broker.lookups) <= 20, broker.lookups           # retried, backing off
    assert broker.close_sends == []                                  # I4: nothing new
    assert sum("UNKNOWN (ref c1)" in a for a in r.alerts) == 1, r.alerts   # once (I10)


@pytest.mark.asyncio
async def test_c5_lookup_error_but_listed_is_managed_as_the_resting_close():
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="error", listed=True)
    print("C5 OBSERVED", "close_sends", [t.strftime("%H:%M:%S") for t in broker.close_sends],
          "violations", broker.violations, "cancels", broker.cancels,
          "c1", broker.orders[broker.lost]["status"], sess["status"], r.alerts)
    assert broker.violations == [], broker.violations               # I4 / I3 order
    assert broker.lost in broker.cancels                            # cancel -> confirm
    assert broker.orders[broker.lost]["status"] == "canceled"
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_i4_429_a_same_ref_close_resend_429_keeps_the_ref_no_second_close():
    """Close-side S4: the reply is lost (c1 landed, resting, listed), the same-ref resend
    gets a 429. Required (I4): c1 stays unresolved, no fresh close beside it."""
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="found",
                                              resend="429", listed=True)
    print("I4/429 OBSERVED", "resends", len(broker.resends), "close_sends",
          [t.strftime("%H:%M:%S") for t in broker.close_sends], "violations",
          broker.violations, "c1", broker.orders[broker.lost]["status"], sess["status"],
          "net", broker.net)
    assert broker.violations == [], broker.violations


@pytest.mark.asyncio
async def test_c2_unlisted_lookup_resting_is_managed_by_the_ref():
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="found", listed=False)
    print("C2u OBSERVED", "close_sends", [t.strftime("%H:%M:%S") for t in broker.close_sends],
          "violations", broker.violations, "cancels", broker.cancels,
          "c1", broker.orders[broker.lost]["status"], sess["status"],
          "work", [{k: c.get(k) for k in ("status", "order_ids", "working_order_id")}
                   for c in sess["data"].get("closes", [])])
    assert broker.violations == [], broker.violations
    assert broker.orders[broker.lost]["status"] != "new"
    assert sess["status"] == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [dict(landed=None, lookup="missing"),
                                dict(landed="resting", lookup="error", listed=True)],
                         ids=["C3", "C5"])
async def test_c3_c5_a_lost_reply_is_not_counted_or_alerted_as_a_rejection(kw):
    clock, feed, broker, r, sess = await _day(**kw)
    print("SIDE OBSERVED", kw, "rejects", r._close_rejects, "alerts", r.alerts)
    assert r._close_rejects == 0
    assert not any("REJECTED" in a for a in r.alerts), r.alerts


@pytest.mark.asyncio
async def test_c4b_once_the_lookup_answers_the_resting_close_is_managed():
    """C4 then C2: the lookup recovers - c1 is found resting, managed as THE close
    (cancel -> confirm -> the last resort), never a second one beside it."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed="resting", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=3), max_steps=4000)
    assert broker.close_sends == []                     # unknown: nothing new (I4)
    broker.lookup = "found"                             # the lookup answers at 15:53
    await run_until(r, clock, PLAN.close - timedelta(seconds=30), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert broker.violations == []
    assert broker.orders[broker.lost]["status"] != "new"          # managed: replaced
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_k1_runner_a_lost_reply_close_is_in_close_unsettled_before_the_post():
    """K1 (runner half) and P5: the close ref is saved BEFORE the POST, so a kill (or a
    crash) mid-POST still sees it."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed="resting", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    seen = {}
    real = broker.submit_spread

    async def spy(s, l, qty, price, opening, **kw):
        if not opening and not seen:
            seen["row"] = (await store.get_session(KEY, DAY))["data"].get("close_unsettled")
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = spy
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=5), max_steps=200)
    assert seen["row"] and seen["row"][0]["ref"] == "c1" and seen["row"][0]["side"] == "close"


@pytest.mark.asyncio
async def test_g1_hold_on_sends_no_close_and_tracks_none():
    """G1: with hold_to_expiry ON (production) nothing in PR B runs: no close order."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed="resting", lookup="error", listed=False)
    r = make(clock, feed, broker, hold_to_expiry=True)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=10), max_steps=6000)
    sess = await store.get_session(KEY, DAY)
    assert [o for o in broker.submits if not o["opening"]] == []
    assert not sess["data"].get("close_unsettled")


@pytest.mark.asyncio
async def test_i10_an_unknown_close_is_looked_up_at_most_every_close_u_retry():
    """I10: two resolves at the same moment look the unknown ref up once (back-off)."""
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="error", listed=False)
    n = len(broker.lookups)
    await r._resolve_close_unsettled(sess)
    await r._resolve_close_unsettled(sess)
    assert len(broker.lookups) - n == 1


@pytest.mark.asyncio
async def test_i7_close_side_an_unknown_close_at_16_00_alerts_once():
    """After the close every DAY order is terminal: the close in close_unsettled is looked
    up; one still unknown is alerted once ("still unresolved after the close")."""
    clock, feed, broker, r, sess = await _day(landed="resting", lookup="error", listed=False)
    await run_until(r, clock, PLAN.close + timedelta(minutes=8), max_steps=4000)
    assert sum("still unresolved after the close" in a and "close order" in a
               for a in r.alerts) == 1, r.alerts


@pytest.mark.asyncio
async def test_i7_close_side_a_close_found_filled_after_16_00_is_booked():
    """The lookup answers after the close: the lost close is booked at its own fill."""
    clock, feed, broker, r, sess = await _day(landed="filled", lookup="error", listed=False)
    assert sess["status"] == "closing"
    broker.lookup = "found"
    await run_until(r, clock, PLAN.close + timedelta(minutes=8), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.30)


async def _plain_closed_day():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed)                                     # nothing lost
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=1), max_steps=6000)
    return clock, feed, broker, r, await store.get_session(KEY, DAY)


@pytest.mark.asyncio
async def test_u_a_booked_close_leaves_close_unsettled():
    """A close that filled and was booked is out of close_unsettled at once."""
    clock, feed, broker, r, sess = await _plain_closed_day()
    assert sess["status"] == "closed"
    assert not sess["data"].get("close_unsettled")


@pytest.mark.asyncio
async def test_u_a_close_already_booked_is_never_booked_twice():
    """A booked close left in close_unsettled (a crash after the booking, before the
    clean-up) is dropped by the resolver - never a second booking."""
    clock, feed, broker, r, sess = await _plain_closed_day()
    oid = sess["data"]["closes"][-1]["order_ids"][-1]
    n, pnl = len(sess["data"]["closes"]), sess["realized_pnl"]
    sess["data"]["close_unsettled"] = [{"id": oid, "ref": None, "side": "close",
                                        "state": "resting"}]
    await store.save(sess)
    sess = await store.get_session(KEY, DAY)
    await r._resolve_close_unsettled(sess)
    sess = await store.get_session(KEY, DAY)
    assert len(sess["data"]["closes"]) == n and sess["realized_pnl"] == pnl
    assert not sess["data"].get("close_unsettled")


@pytest.mark.asyncio
async def test_c6_a_drop_after_a_lost_close_that_never_landed_is_not_priced_at_the_limit():
    """The lost close never landed (the lookup later says missing) but the ledger drops
    (closed elsewhere): never booked at the last limit - unpriced, alerted, by hand."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed=None, lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    broker.lookup = "missing"
    broker.net = {SHORT: 0, LONG: 0}                      # closed elsewhere
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=2), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("exit_debit") is None and sess["realized_pnl"] is None
    assert any("no fill price is known" in a for a in r.alerts), r.alerts


@pytest.mark.asyncio
async def test_i3_the_last_resort_never_cancels_the_known_close_beside_an_unknown_one():
    """I3 with I4: an unknown close in close_unsettled next to the known resting close at
    15:55 - the known one is left alone (nothing could replace it)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, lookup="error")
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    feed.quotes[SHORT]["mid"] = 0.60                     # the 15:50 close rests
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=6000)
    sess = await store.get_session(KEY, DAY)
    known = sess["data"]["closes"][-1].get("working_order_id")
    assert known and broker.orders[known]["status"] == "new"
    sess["data"].setdefault("close_unsettled", []).append(
        {"id": None, "ref": "cx", "side": "close", "state": "unknown"})
    await store.save(sess)
    feed.quotes[SHORT]["ask"] = feed.quotes[SHORT]["ask"] + 0.05   # a re-price is due
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=40), max_steps=2000)
    assert known not in broker.cancels and broker.orders[known]["status"] == "new"
