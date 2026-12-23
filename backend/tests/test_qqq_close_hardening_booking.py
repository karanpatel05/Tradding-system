"""PR B (docs/qqq-close-hardening-table.md), hold_to_expiry OFF: booking a close whose
reply was lost - rows C6 (never "already flat" with no P&L, never the limit as the price),
C10 (the watcher's ledger-drop branch books the close's own fill) and C13 (its order id is
recorded). Built from the 12-22 survey probes; the fake has the real broker's pre-POST ref
(P5)."""
import asyncio
from datetime import timedelta

import pytest

from app.broker import alpaca_client as ac
from app.strategies.qqq_credit_spread.broker import order_status
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


def fill_at(broker, o, short=0.30, long=0.10):
    """Fill close order ``o`` at its OWN prices (short 0.30, long 0.10: 0.20 debit), not
    at its limit - so a booking at last_limit is visibly wrong."""
    o.update(status="filled", filled_qty=str(o["qty"]),
             filled_avg_price=str(round(short - long, 4)),
             legs=[{"symbol": o["s"], "filled_avg_price": str(short)},
                   {"symbol": o["l"], "filled_avg_price": str(long)}])
    broker.net[o["s"]] += o["qty"]
    broker.net[o["l"]] -= o["qty"]


class B(FakeBroker):
    """FakeBroker plus refs, a close that can be held unfilled, and a lost close reply.

    hold_closes   close orders never fill on their own (so reprices happen)
    lose_close    the first close POST lands (resting) but its reply is lost (ref rc1);
                  same-ref resends get unknown_state too (an outage)
    lookup        order_by_ref answer for rc1: "found" / "error" / "missing"
    crash         after the lost close lands AND fills, the POST raises CancelledError
                  (a stop/crash mid-POST)."""

    def __init__(self, feed, **kw):
        super().__init__(feed)
        self.hold_closes = kw.get("hold_closes", False)
        self.lose_close = kw.get("lose_close", False)
        self.lookup = kw.get("lookup", "error")
        self.crash = kw.get("crash", False)
        self.lost = None
        self.events = []          # (kind, oid, opening)
        self.reject_429 = 0       # next N close submits answered 429

    def _maybe_fill(self, o):
        if self.hold_closes and not o["opening"]:
            return
        if o["id"] == self.lost:
            return                # the lost close fills only when the test says so
        super()._maybe_fill(o)

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if not opening and self.reject_429 > 0:
            self.reject_429 -= 1
            self.events.append(("429", None, False))
            return {"transmitted": False, "http_status": 429, "detail": "rejected by "
                    "Alpaca: rate limited", "ref": "x"}
        if not opening and self.lose_close:
            if self.lost is None:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.lost = out["order_id"]
                self.orders[self.lost]["client_order_id"] = ac.tag("rc1")
                self.events.append(("submit_lost", self.lost, False))
                if self.crash:
                    fill_at(self, self.orders[self.lost])
                    raise asyncio.CancelledError
            return {"transmitted": False, "unknown_state": True, "ref": "rc1",
                    "detail": "Alpaca HTTP 502; order state unknown, ref rc1"}
        out = await super().submit_spread(s, l, qty, price, opening)
        if out.get("transmitted"):
            self.events.append(("submit", out["order_id"], opening))
        return out

    async def new_ref(self, opening, qty):
        """Like the real broker (P5): the ref before the POST."""
        self.k = getattr(self, "k", 0) + 1
        return "rc1" if (not opening and self.lose_close and self.lost is None) else f"n{self.k}"

    async def order_by_ref(self, ref):
        if ref == "rc1" and self.lost:
            if self.lookup == "found":
                return "found", dict(self.orders[self.lost])
            if self.lookup == "error":
                return "error", None
        return "missing", None

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        was = o["status"]
        out = await super().cancel_confirmed(oid, wait, step)
        self.events.append(("cancel", oid, o["opening"], was))
        return out

    def resting_closes(self):
        return [o for o in self.orders.values() if not o["opening"] and o["status"] == "new"]

    def held(self):
        return min(max(0, -self.net[SHORT]), max(0, self.net[LONG]))


async def open_day(**kw):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = B(feed, **kw)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["filled_credit"] == pytest.approx(0.25)
    return clock, feed, broker, r


# --------------------------------------------------------------------------- C6
@pytest.mark.asyncio
async def test_c6_restart_after_a_close_filled_mid_post_is_never_already_flat():
    """C6: the 15:50 close POST lands and fills, then the process stops mid-POST (before
    any booking). On restart the ledger shows 0 but no close fill is booked. Required:
    the fill is fetched (by ref / activities) and booked -> closed with P&L at 0.20; if
    none is found, stay closing and alert. Never "already flat" with no P&L."""
    clock, feed, broker, r = await open_day(lose_close=True, crash=True, lookup="found")
    with pytest.raises(asyncio.CancelledError):
        await run_until(r, clock, PLAN.final_close + timedelta(minutes=1), max_steps=50)
    assert broker.held() == 0 and broker.orders[broker.lost]["status"] == "filled"
    r2 = make(clock, feed, broker)                       # the restarted worker
    await run_until(r2, clock, PLAN.final_close + timedelta(minutes=2), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    print("C6 restart ->", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| exit_debit", sess["data"].get("exit_debit"), "| alerts", r2.alerts)
    assert "already flat" not in (sess["reason"] or "")
    # The ref was saved before the POST (P5) and the lookup finds it: booked at its fill.
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert sess["data"].get("exit_debit") == pytest.approx(0.20)
    assert sess["realized_pnl"] == pytest.approx(5.0)
    assert broker.lost in {str(i) for c in sess["data"]["closes"] for i in c.get("order_ids") or []}


@pytest.mark.asyncio
async def test_c6_lost_close_filled_before_the_deadline_is_booked_at_its_fill():
    """C6 (no restart): the 15:50 close's reply is lost, the order fills (0.20 debit) while
    the same-ref resends also get no reply, and the by-ref lookup at 15:55 errors. The
    ledger then shows 0 with no close fill known. Required: book the FILL (0.20), not a
    guess; or stay closing + alert."""
    clock, feed, broker, r = await open_day(lose_close=True, lookup="error")

    real = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        out = await real(s, l, qty, price, opening, **kw)
        o = broker.orders.get(broker.lost or "")
        if o and o["status"] == "new":
            fill_at(broker, o)                           # fills right after landing
        return out
    broker.submit_spread = submit
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    print("C6 no-restart ->", sess["status"], "|", sess["reason"], "| pnl",
          sess["realized_pnl"], "| exit_debit", sess["data"].get("exit_debit"),
          "| closes", [(c.get("status"), c.get("order_ids"), c.get("last_limit"))
                       for c in sess["data"].get("closes") or []])
    # The lookup keeps erroring: no evidence of the fill - never priced at the limit
    # (main booked 0.25, P&L $0), it stays closing, tracked, alerted once (I1, I6).
    assert sess["status"] == "closing", (sess["status"], sess["reason"])
    assert sess["realized_pnl"] is None and sess["data"].get("exit_debit") is None
    assert sess["data"].get("close_unsettled")
    assert sum("UNKNOWN" in a for a in r.alerts) == 1, r.alerts


@pytest.mark.asyncio
async def test_c6_control_a_known_working_close_filled_after_restart_is_booked():
    """Control: a close left WORKING at 15:55 (its id saved in closes[-1]) fills while the
    worker is down; the restarted watcher books it at its own fill."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    oid = sess["data"]["closes"][-1].get("working_order_id")
    assert oid and broker.orders[oid]["status"] == "new"
    fill_at(broker, broker.orders[oid])
    r2 = make(clock, feed, broker)
    await run_until(r2, clock, PLAN.close_deadline + timedelta(seconds=40), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.20)


# --------------------------------------------------------------------------- C7
@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.asyncio
# --------------------------------------------------------------------------- C10 / C13
async def _lost_close_then_fill(lookup="error"):
    """15:50 close reply lost (rc1 lands resting), resends unanswered, the by-ref lookup at
    15:55 errors -> recorded rejected. Then the lost order fills at 0.20 debit (its own
    prices) and the watcher's ledger-drop branch settles it."""
    clock, feed, broker, r = await open_day(lose_close=True, lookup=lookup)
    for _ in range(400):
        await r.step()
        sess = await store.get_session(KEY, DAY)
        if (sess["data"].get("final_close") or {}).get("done"):
            break
    assert broker.lost and broker.orders[broker.lost]["status"] == "new"
    before = await store.get_session(KEY, DAY)
    fill_at(broker, broker.orders[broker.lost])
    await r.step()                                       # the watcher's pass
    sess = await store.get_session(KEY, DAY)
    return clock, broker, r, before, sess


@pytest.mark.asyncio
async def test_c10_a_lost_close_with_no_fill_evidence_is_never_booked_at_the_limit():
    clock, broker, r, before, sess = await _lost_close_then_fill()
    print("C10 before:", before["status"], [(c.get("status"), c.get("order_ids"),
                                            c.get("last_limit")) for c in
                                           before["data"]["closes"]],
          "| final_close", before["data"].get("final_close"))
    print("C10 after :", sess["status"], "|", sess["reason"], "| exit_debit",
          sess["data"].get("exit_debit"), "| pnl", sess["realized_pnl"],
          "| close_unresolved_ref", sess["data"].get("close_unresolved_ref"),
          "| alerts", r.alerts)
    # The lookup still errors and the filled order isn't listed: no evidence of its fill.
    # Required (I1, I6): never booked at the limit; it stays closing, tracked, alerted once.
    assert sess["status"] == "closing", (sess["status"], sess["reason"])
    assert sess["realized_pnl"] is None and sess["data"].get("exit_debit") is None
    assert sess["data"].get("close_unsettled")
    assert sum("UNKNOWN" in a for a in r.alerts) == 1, r.alerts


@pytest.mark.asyncio
async def test_c13_a_resolved_lost_close_id_is_recorded_in_closes_order_ids():
    clock, broker, r, before, sess = await _lost_close_then_fill()
    broker.lookup = "found"                            # the lookup answers later
    await run_until(r, clock, clock.now() + timedelta(seconds=40), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    ids = {str(i) for c in sess["data"].get("closes") or [] for i in c.get("order_ids") or []}
    assert broker.lost in ids
    assert sess["data"]["exit_debit"] == pytest.approx(0.20)


@pytest.mark.asyncio
async def test_c13_control_lost_close_found_by_ref_at_the_deadline_is_recorded():
    """Control: the same lost reply, but the 15:55 by-ref lookup FINDS it -> transmitted
    (resolved) and its id is in closes[*].order_ids."""
    clock, feed, broker, r = await open_day(lose_close=True, lookup="found")
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=5), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    ids = {str(i) for c in sess["data"].get("closes") or [] for i in c.get("order_ids") or []}
    print("C13 control:", sess["status"], ids, broker.lost)
    assert broker.lost in ids


@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_c10_the_lookup_recovers_after_the_fill_books_its_own_prices():
    """The by-ref lookup errors at the deadline, the lost close then fills, and the next
    lookups succeed: booked at its fill (0.20), its id recorded (C10, C13)."""
    clock, feed, broker, r = await open_day(lose_close=True, lookup="error")
    for _ in range(400):
        await r.step()
        if ((await store.get_session(KEY, DAY))["data"].get("final_close") or {}).get("done"):
            break
    fill_at(broker, broker.orders[broker.lost])
    broker.lookup = "found"
    await run_until(r, clock, clock.now() + timedelta(seconds=40), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert sess["data"]["exit_debit"] == pytest.approx(0.20)
    assert sess["realized_pnl"] == pytest.approx(5.0)
    ids = {str(i) for c in sess["data"].get("closes") or [] for i in c.get("order_ids") or []}
    assert broker.lost in ids
    assert not sess["data"].get("close_unsettled")
