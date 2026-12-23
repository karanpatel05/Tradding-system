"""PR B2a (docs/qqq-close-hardening-table.md, C7), hold_to_expiry OFF: a re-price is cancel ->
confirm -> send in one step, and a replacement refused outright (a 422, a 429 burst) or a
ledger read failing right after the cancel never leaves the day with no resting close; a
429 burst never reaches the reject cap. From the 12-22 survey probes."""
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
async def _step_checked(r, broker, viol, label):
    """One step; then I3/I4 checks on the events it produced."""
    n0 = len(broker.events)
    await r.step()
    new = broker.events[n0:]
    sess = await store.get_session(KEY, DAY)
    holding = sess["status"] in ("open", "closing")
    if holding and broker.held() > 0 and not broker.resting_closes():
        cancelled = [e for e in new if e[0] == "cancel" and not e[2] and e[3] == "new"]
        if cancelled:
            viol.append((label, r.clock.now().strftime("%H:%M:%S"),
                         "cancelled a resting close, none resting after the step", new))
    return new


@pytest.mark.asyncio
async def test_c7_reprices_cancel_confirm_send_in_one_step_1550_to_1555():
    """C7: the 15:50 close rests unfilled and re-prices (mid rule + concessions, then the
    15:55 takeable). Every cancel of a resting close is followed by its replacement in the
    same step; never two closes resting (I4); after each step a close rests (I3)."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=60):
        await _step_checked(r, broker, viol, "reprice")
        assert len(broker.resting_closes()) <= 1, "two closes resting (I4)"
    submits = [e for e in broker.events if e[0] == "submit" and not e[2]]
    cancels = [e for e in broker.events if e[0] == "cancel" and not e[2] and e[3] == "new"]
    print("C7 reprice: close submits", len(submits), "cancels of resting", len(cancels))
    assert len(submits) >= 2 and cancels                 # reprices did happen
    # order: each close submit after the first is preceded by the cancel of the last one
    seq = [e for e in broker.events if not e[2] and e[0] in ("submit", "cancel")]
    for i, e in enumerate(seq):
        if e[0] == "submit":
            resting_before = [x for x in seq[:i] if x[0] == "submit"]
            if resting_before:
                prev = resting_before[-1][1]
                assert any(x[0] == "cancel" and x[1] == prev for x in seq[:i]), (e, prev)
    assert not viol, viol


@pytest.mark.asyncio
async def test_c7_an_unconfirmed_reprice_cancel_sends_nothing_and_keeps_the_close():
    clock, feed, broker, r = await open_day(hold_closes=True)
    real = broker.cancel_confirmed

    async def sticky(oid, wait=6.0, step=0.25):
        o = broker.orders[oid]
        if not o["opening"]:
            broker.events.append(("cancel_pending", oid, False, o["status"]))
            return {**dict(o), "status": "pending_cancel"}
        return await real(oid, wait, step)
    broker.cancel_confirmed = sticky
    while clock.now() < PLAN.close_deadline + timedelta(seconds=60):
        await r.step()
        assert len(broker.resting_closes()) == 1          # the first close keeps resting
    submits = [e for e in broker.events if e[0] == "submit" and not e[2]]
    assert len(submits) == 1, submits                    # never a second close (I4)


@pytest.mark.asyncio
async def test_c7_last_resort_replacement_refused_429_leaves_no_resting_close():
    """C7/I3 at the 15:55 last resort: the resting 15:50 close is cancel-confirmed, and its
    replacement gets 429s through the quick window. Required: the day is never left with
    no resting close while it holds (cancel only with a replacement)."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=1), max_steps=4000)
    assert len(broker.resting_closes()) == 1
    broker.reject_429 = 5
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=40):
        await _step_checked(r, broker, viol, "429")
    print("C7 429 viol:", [(v[1], v[2]) for v in viol])
    assert not viol, [(v[0], v[1], v[2]) for v in viol]


@pytest.mark.asyncio
async def test_c7_last_resort_ledger_read_timeout_after_cancel_leaves_no_resting_close():
    """C7/I3: _last_resort cancel-confirms the resting close, then _close's ledger read
    times out (transient) before the replacement is sent."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=1), max_steps=4000)
    real = broker.cancel_confirmed
    armed = {"on": True}

    async def cancel(oid, wait=6.0, step=0.25):
        out = await real(oid, wait, step)
        if armed["on"] and not broker.orders[oid]["opening"] \
                and clock.now() >= PLAN.close_deadline:
            armed["on"] = False
            broker.transient_fails = 1                   # the next ledger read times out
        return out
    broker.cancel_confirmed = cancel
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=40):
        await _step_checked(r, broker, viol, "timeout")
    print("C7 timeout viol:", [(v[1], v[2]) for v in viol])
    assert not viol, [(v[0], v[1], v[2]) for v in viol]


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
async def test_c7_mid_rule_reprices_with_moving_quotes_keep_one_resting_close():
    """C7 inside _work_order (15:50-15:55): the mid moves every few seconds, so the close
    is re-priced (cancel -> confirm -> send) many times within ONE step. Checked on every
    broker call: never two closes resting (I4); a cancel of the resting close is always
    followed by a new close submit before any other step boundary (I3)."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    base = feed.option_quotes

    async def moving(occs, expiry, max_age=30):
        q = await base(occs, expiry, max_age)
        k = int((clock.now() - PLAN.final_close).total_seconds() // 4) % 5
        if SHORT in q and clock.now() >= PLAN.final_close:
            q[SHORT] = {"bid": .44 + .01 * k, "ask": .48 + .01 * k, "mid": .46 + .01 * k}
        return q
    feed.option_quotes = moving
    real_submit = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        if not opening:
            assert not broker.resting_closes(), "a close sent beside a resting one (I4)"
        return await real_submit(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=30):
        await _step_checked(r, broker, viol, "moving")
    submits = [e for e in broker.events if e[0] == "submit" and not e[2]]
    print("C7 moving: close submits", len(submits))
    assert len(submits) >= 5
    seq = [e for e in broker.events if not e[2] and e[0] in ("submit", "cancel")]
    assert seq[-1][0] == "submit" or broker.held() == 0
    assert not viol, viol


@pytest.mark.asyncio
async def test_c7_mid_rule_reprice_replacement_rejected_leaves_no_resting_close():
    """C7/I3 inside _work_order (15:50-15:55): a mid move triggers a re-price; the resting
    close is cancel-confirmed and its replacement is REJECTED (a non-429 4xx). Required:
    never left holding with no resting close after the step."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    base = feed.option_quotes

    async def moving(occs, expiry, max_age=30):
        q = await base(occs, expiry, max_age)
        if SHORT in q and clock.now() >= PLAN.final_close + timedelta(seconds=10):
            q[SHORT] = {"bid": .47, "ask": .51, "mid": .49}
        return q
    feed.option_quotes = moving
    real_submit = broker.submit_spread
    n = {"close": 0}

    async def submit(s, l, qty, price, opening, **kw):
        if not opening:
            n["close"] += 1
            if n["close"] == 2:
                broker.events.append(("rejected", None, False))
                return {"transmitted": False, "http_status": 422,
                        "detail": "rejected by Alpaca: insufficient buying power"}
        return await real_submit(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    viol = []
    stamps = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=30):
        await _step_checked(r, broker, viol, "reject")
        stamps.append((clock.now().strftime("%H:%M:%S"), len(broker.resting_closes())))
    gap = [t for t, k in stamps if k == 0]
    print("C7 reject: viol", [(v[1], v[2]) for v in viol], "no-resting at", gap[:3], "..",
          gap[-1:] if gap else None, "closes", n["close"])
    assert not viol, [(v[0], v[1], v[2]) for v in viol]


@pytest.mark.asyncio
@pytest.mark.parametrize("burst", [8])
async def test_c7_severity_a_429_burst_at_1555_reaches_the_reject_cap(burst):
    """Severity only: a burst of 429s at the 15:55 last resort - do 429s count toward
    CLOSE_MAX_REJECTS (ending all closes for the day)?"""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=1), max_steps=4000)
    broker.reject_429 = burst
    while clock.now() < PLAN.close - timedelta(seconds=25):
        await r.step()
    print("C7 burst", burst, "rejects", r._close_rejects, "resting", len(broker.resting_closes()),
          "alerts", [a[:70] for a in r.alerts])
    assert r._close_rejects < 4 and broker.resting_closes()




# --- C7c, C7d, and the refusal rule -------------------------------------------------------
def test_c7_only_a_definitive_refusal_is_resent_at_the_old_limit():
    """Never after a lost reply (unknown_state: it may have landed - B1's I4) or a confirmed
    not-landed; a 429, or a 422 that isn't an intent mismatch, is."""
    from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner as R
    assert R._definitive_refusal({"transmitted": False, "http_status": 429})
    assert R._definitive_refusal({"transmitted": False, "http_status": 422,
                                  "detail": "rejected by Alpaca: limit price out of range"})
    assert not R._definitive_refusal({"transmitted": False, "http_status": 422,
                                      "detail": "position intent mismatch, inferred: "
                                                "buy_to_open"})
    assert not R._definitive_refusal({"transmitted": False, "unknown_state": True, "ref": "x"})
    assert not R._definitive_refusal({"transmitted": False, "not_landed": True})
    assert not R._definitive_refusal({"transmitted": False, "http_status": 403})
    assert not R._definitive_refusal({"transmitted": True, "order_id": "o9"})


@pytest.mark.asyncio
async def test_c7c_a_429_on_the_first_close_is_never_a_rejection():
    clock, feed, broker, r = await open_day()
    broker.reject_429 = 3
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    assert r._close_rejects == 0
    assert not any("REJECTED" in a or "ABANDONED" in a for a in r.alerts), r.alerts
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_c7d_at_the_cap_the_close_is_abandoned_and_the_1604_path_classifies_it():
    """Every close is refused (422): at the cap the alert says the close is ABANDONED and the
    spread held to expiry; the after-close check classifies it (expiry_pending with a
    provisional P&L), never a silent 'still open' error."""
    clock, feed, broker, r = await open_day()
    real = broker.submit_spread

    async def refuse(s, l, qty, price, opening, **kw):
        if not opening:
            broker.events.append(("422", None, False))
            return {"transmitted": False, "http_status": 422,
                    "detail": "rejected by Alpaca: some other reason"}
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = refuse
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert len([a for a in r.alerts if "ABANDONED" in a and "holding to expiry" in a]) == 1
    assert sess["data"].get("close_abandoned")
    assert sess["status"] == "expiry_pending", (sess["status"], sess["reason"])
    assert sess["data"]["held_to_expiry"]["kind"] in ("otm", "itm", "pin")
    assert not any("still open after the close" in a for a in r.alerts), r.alerts


@pytest.mark.asyncio
async def test_c7c_a_429_burst_past_the_deadline_is_rate_limited_never_a_rejection():
    """Every close send gets a 429 from 15:50 to past 15:55: the send gives up at its
    deadline as rate_limited - never counted toward the cap, never a REJECTED alert."""
    clock, feed, broker, r = await open_day()
    broker.reject_429 = 10**6
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=40), max_steps=6000)
    assert r._close_rejects == 0
    assert not any("REJECTED" in a or "ABANDONED" in a for a in r.alerts), r.alerts
    sess = await store.get_session(KEY, DAY)
    assert any(c.get("status") == "rate_limited" for c in sess["data"].get("closes") or [])


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["backoff", "capped"])
async def test_c7b_the_last_resort_never_cancels_while_the_cap_or_backoff_is_due(why):
    clock, feed, broker, r = await open_day(hold_closes=True)
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    oid = sess["data"]["closes"][-1].get("working_order_id")
    assert oid and broker.orders[oid]["status"] == "new"
    if why == "backoff":
        r._close_retry_at = clock.now() + timedelta(minutes=5)
    else:
        from app.strategies.qqq_credit_spread.runner import CLOSE_MAX_REJECTS
        r._close_rejects = CLOSE_MAX_REJECTS
    n = len(broker.cancels)
    await r._last_resort(PLAN, sess, clock.now())
    assert broker.cancels[n:] == [] and broker.orders[oid]["status"] == "new"


@pytest.mark.asyncio
async def test_c7c_a_429_storm_to_the_bell_never_spins():
    """429s from 15:50 to the bell: each attempt waits the watcher's pace (never a tight
    loop of sends and records - C9)."""
    clock, feed, broker, r = await open_day()
    broker.reject_429 = 10**6
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=6000)
    sess = await store.get_session(KEY, DAY)
    assert clock.now() >= PLAN.close - timedelta(seconds=6)      # time moved on, no spin
    assert len(sess["data"].get("closes") or []) <= 60
    assert r._close_rejects == 0
