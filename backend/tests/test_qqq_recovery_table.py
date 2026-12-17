"""One case per row of docs/qqq-recovery-table.md (the PM, 2026-12-16): every entry, recovery
and close path where an order's state can be unsure. Rules: a lookup ERROR is never
treated as MISSING; cancels and ledger reads come before any early return; when unsure
the day stays managed (entering / the close re-checked) with an alert."""
from datetime import datetime, time, timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

GOOD = {SHORT: {"bid": .44, "ask": .48, "mid": .46}, LONG: {"bid": .20, "ask": .22, "mid": .21}}
AT_1501 = datetime.combine(DAY, time(15, 1), PLAN.entry.tzinfo)


def _fill(broker, o):
    o.update(status="filled", filled_qty=str(o["qty"]), filled_avg_price=str(o["price"]),
             legs=[{"symbol": o["s"], "filled_avg_price": "0.44"},
                   {"symbol": o["l"], "filled_avg_price": str(round(0.44 - o["price"], 4))}])
    sign = -1 if o["opening"] else 1
    broker.net[o["s"]] += sign * o["qty"]
    broker.net[o["l"]] -= sign * o["qty"]


class _EntryLost(FakeBroker):
    """The first OPENING submit's reply is lost (ref r1). ``landed``: "filled" / "resting"
    / None (nothing landed). Same-ref resends get 429s. order_by_ref answers ``lookup``."""
    def __init__(self, feed, landed, lookup, clock):
        super().__init__(feed, fill_open=False)
        self.landed, self.lookup, self.clock = landed, lookup, clock
        self.lost, self.lost_at, self.calls = None, None, 0

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if opening and kw.get("ref") == "r1":
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        if opening and self.calls == 0:
            self.calls += 1
            self.lost_at = self.clock.now()
            if self.landed:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.lost = out["order_id"]
                if self.landed == "filled":
                    _fill(self, self.orders[self.lost])
            return {"transmitted": False, "unknown_state": True, "ref": "r1",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return await super().submit_spread(s, l, qty, price, opening)

    async def order_by_ref(self, ref):
        if self.lookup == "error":
            return "error", None
        if self.lookup == "found" and self.lost:
            return "found", dict(self.orders[self.lost])
        return "missing", None


ENTRY_LOST = {   # row: (landed, lookup, paused, expected status, entry_order status)
    "E1": ("filled", "found", True, "open", "filled"),
    "E2": ("resting", "found", True, "skipped", "paused"),
    "E3": (None, "missing", True, "skipped", "paused"),
    "E4": ("resting", "error", True, "entering", "cancel_unconfirmed"),
    "E5": ("filled", "found", False, "open", "filled"),
    "E6": ("resting", "found", False, "skipped", "unfilled_by_deadline"),
    "E7": (None, "missing", False, "skipped", "rejected"),
    "E8": ("resting", "error", False, "entering", "cancel_unconfirmed"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", sorted(ENTRY_LOST))
async def test_entry_reply_lost(row):
    landed, lookup, paused, want_status, want_work = ENTRY_LOST[row]
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _EntryLost(feed, landed, lookup, clock)
    r = make(clock, feed, broker, entry_price="natural")
    if paused:
        async def is_paused():
            return broker.lost_at is not None and \
                (clock.now() - broker.lost_at).total_seconds() >= 0.5
        r.entries_paused_fn = is_paused
        # E4: one step after the entry (recovery runs on the next step)
        until = PLAN.entry + timedelta(seconds=40) if row == "E4" else PLAN.entry + timedelta(minutes=2)
    else:
        until = AT_1501
    await run_until(r, clock, until, max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    opens = [o for o in broker.submits if o["opening"]]
    assert len(opens) <= 1, row                                       # never a second entry
    assert sess["status"] == want_status, (row, sess["status"], sess["reason"])
    assert sess["data"]["entry_order"]["status"] == want_work, row
    if want_work == "cancel_unconfirmed":
        assert sess["data"]["entry_order"]["unresolved_ref"] == "r1"
        assert any("state UNKNOWN" in m for m in r.alerts)
    if landed == "resting":                       # a resting order is never left live
        assert broker.orders[broker.lost]["status"] == "canceled", row


class _Sticky(FakeBroker):
    """Opening cancels stay pending_cancel (unconfirmed)."""
    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if o["opening"]:
            return {**dict(o), "status": "pending_cancel"}
        return await super().cancel_confirmed(oid, wait, step)


ENTRY_OK = {   # row: (cancel confirmed, paused, expected status, entry_order status, alert)
    "E9": (True, True, "skipped", "paused", None),
    "E10": (False, True, "entering", "cancel_unconfirmed", "cancel NOT confirmed"),
    "E11": (True, False, "skipped", "unfilled_by_deadline", None),
    "E12": (False, False, "entering", "cancel_unconfirmed", "cancel NOT confirmed"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", sorted(ENTRY_OK))
async def test_entry_reply_ok(row):
    confirmed, paused, want_status, want_work, alert = ENTRY_OK[row]
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = (FakeBroker if confirmed else _Sticky)(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    if paused:
        async def is_paused():
            return clock.now() >= PLAN.entry + timedelta(seconds=25)
        r.entries_paused_fn = is_paused
        until = PLAN.entry + timedelta(seconds=50)
    else:
        until = AT_1501
    await run_until(r, clock, until, max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == want_status, (row, sess["reason"])
    assert sess["data"]["entry_order"]["status"] == want_work
    if alert:
        assert any(alert in m for m in r.alerts)


# --- recovery of an entering day ---------------------------------------------------------
class _Recovery(FakeBroker):
    def __init__(self, feed, *, listed=True, sticky=False, lookup=None, ref_order=None):
        super().__init__(feed, fill_open=False)
        self.listed, self.sticky, self.lookup, self.ref_order = listed, sticky, lookup, ref_order

    async def working_orders(self, symbols):
        if not self.listed:
            return []                                           # a stale listing
        return [dict(o) for o in self.orders.values()
                if o["status"] == "new" and {o["s"], o["l"]} & symbols]

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if self.sticky:
            return {**dict(o), "status": "pending_cancel"}
        if o["status"] == "new":
            o["status"] = "canceled"
        return dict(o)

    async def order_by_ref(self, ref):
        if self.lookup == "error":
            return "error", None
        if self.lookup == "found":
            return "found", dict(self.orders[self.ref_order])
        return "missing", None


def _order(broker, oid, status="new"):
    broker.orders[oid] = {"id": oid, "status": "new", "qty": 1, "price": 0.22,
                          "opening": True, "s": SHORT, "l": LONG, "filled_qty": "0",
                          "legs": []}
    if status == "filled":
        _fill(broker, broker.orders[oid])


RECOVERY = {   # row: (broker kwargs, orders {id: status}, entry_order, expected status)
    "R1": ({}, {"o1": "new"}, {"working_order_id": "o1"}, "skipped"),
    "R2": ({"sticky": True}, {"o1": "new"}, {"working_order_id": "o1"}, "entering"),
    "R3": ({"listed": False}, {"o1": "new"}, {"working_order_id": "o1"}, "skipped"),
    "R4": ({"lookup": "found", "ref_order": "o2", "listed": False}, {"o2": "new"},
           {"unresolved_ref": "r1"}, "skipped"),
    "R5": ({"lookup": "found", "ref_order": "o2"}, {"o2": "filled"}, {"unresolved_ref": "r1"},
           "open"),
    "R6": ({"lookup": "missing"}, {}, {"unresolved_ref": "r1"}, "skipped"),
    "R7": ({"lookup": "error"}, {"o2": "filled"}, {"unresolved_ref": "r1"}, "open"),
    "R8": ({"lookup": "error", "listed": False}, {"o2": "new"}, {"unresolved_ref": "r1"},
           "entering"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", sorted(RECOVERY))
async def test_recovery_of_an_entering_day(row):
    kw, orders, entry_order, want = RECOVERY[row]
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, **kw)
    for oid, status in orders.items():
        _order(broker, oid, status)
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        quantity=1, limit_credit=0.22,
                        entry_order={"status": "cancel_unconfirmed", **entry_order})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == want, (row, sess["reason"])
    if row in ("R1", "R3", "R4"):                 # the known/ref order is cancelled first
        assert broker.orders[next(iter(orders))]["status"] == "canceled"
    if want == "open":                            # then managed to the 15:50 close
        await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=4000)
        assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
async def test_r9_an_unresolved_entering_day_holding_nothing_at_1604_is_skipped():
    clock = FakeClock(PLAN.close + timedelta(minutes=4))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="error", listed=False)
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG}, quantity=1,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r._after_close(r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "unresolved" in sess["reason"]
    assert not any("still open after the close" in m for m in r.alerts)


# --- a close whose reply was lost -----------------------------------------------------------
class _CloseLost(FakeBroker):
    """The FIRST close submit's reply is lost (ref c1). ``landed`` "filled"/"resting"/None;
    same-ref resends 429; order_by_ref answers ``lookup``; a resting lost close never
    fills by itself. Later closes fill normally."""
    def __init__(self, feed, landed, lookup):
        super().__init__(feed)
        self.landed, self.lookup, self.lost, self.done = landed, lookup, None, False

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if not opening and kw.get("ref") == "c1":
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        if not opening and not self.done:
            self.done = True
            if self.landed:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.lost = out["order_id"]
                if self.landed == "filled":
                    _fill(self, self.orders[self.lost])
            return {"transmitted": False, "unknown_state": True, "ref": "c1",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return await super().submit_spread(s, l, qty, price, opening)

    def _maybe_fill(self, o):
        if o["id"] == self.lost and o["status"] == "new":
            return                                       # the lost close never fills
        return super()._maybe_fill(o)

    async def order_by_ref(self, ref):
        if self.lookup == "error":
            return "error", None
        if self.lookup == "found" and self.lost:
            return "found", dict(self.orders[self.lost])
        return "missing", None


CLOSE = {   # row: (landed, lookup, expected final status, max close orders that landed)
    "C1": ("filled", "found", "closed", 1),
    "C2": ("resting", "found", "closed", 2),
    "C3": (None, "missing", "closed", 1),
    "C4": ("resting", "error", None, 1),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", sorted(CLOSE))
async def test_close_reply_lost(row):
    landed, lookup, want, max_landed = CLOSE[row]
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, landed, lookup)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    closes = [o for o in broker.orders.values() if not o["opening"]]
    assert len(closes) <= max_landed, (row, [(o["id"], o["status"]) for o in closes])
    live = [o for o in closes if o["status"] == "new"]
    assert len(live) <= 1, row                       # never two close orders resting
    if want:
        assert sess["status"] == want, (row, sess["status"], sess["reason"])
    else:                                            # C4: unknown - never a second close
        assert sess["data"].get("close_unresolved_ref") == "c1"
        assert any("state UNKNOWN" in m for m in r.alerts)


# --- round 6 (CODE REVIEWER on c92c925): new rows and stronger cases -------------------------
from app.broker import alpaca_client as _ac  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("coid", [True, False])
async def test_c5_a_listed_lost_close_with_a_failing_lookup(coid):
    """B1. The 15:50 close (reply lost, ref c1) RESTS and is listed; order_by_ref fails
    all day. With its tagged client id in the listing it is FOUND there: cancelled
    (confirmed) and the close proceeds -> closed. Without a match nothing is cancelled
    while it stays unknown: it keeps working (never zero closes working), no new close."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, "resting", "error")
    real_submit = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        out = await real_submit(s, l, qty, price, opening, **kw)
        if broker.lost and coid:
            broker.orders[broker.lost]["client_order_id"] = _ac.tag("c1")
        return out
    broker.submit_spread = submit
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    working_seen = []
    real_cancel = broker.cancel_confirmed

    async def cancel(oid, wait=6.0, step=0.25):
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = cancel
    t = PLAN.close_deadline
    await run_until(r, clock, t, max_steps=4000)
    while clock.now() < PLAN.close - timedelta(seconds=30):
        await r.step()
        working_seen.append(len([o for o in broker.orders.values()
                                 if not o["opening"] and o["status"] == "new"]))
    sess = await store.get_session(KEY, DAY)
    if coid:
        assert broker.orders[broker.lost]["status"] == "canceled"
        assert sess["status"] == "closed", sess["reason"]
    else:
        assert broker.orders[broker.lost]["status"] == "new"     # never cancelled blind
        assert min(working_seen) >= 1                            # a close always working
        assert len([o for o in broker.orders.values() if not o["opening"]]) == 1


@pytest.mark.asyncio
async def test_c1b_a_found_filled_close_is_booked_at_its_fill_price():
    """S4. The close ref resolves (in _close) to an order that FILLED: it is booked at its
    own fill prices (realized P&L known), not as an unpriced 'already flat'."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, "resting", "error")
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=2), max_steps=4000)
    assert broker.lost is not None
    _fill(broker, broker.orders[broker.lost])                   # it filled after all
    broker.lookup = "found"
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["realized_pnl"] is not None
    assert "already flat" not in sess["reason"]


@pytest.mark.asyncio
async def test_c2b_a_found_close_whose_cancel_sticks_blocks_a_new_close():
    """S5: a found close_unresolved_ref must be cancelled AND confirmed before any new
    close: with a sticky cancel nothing new is sent."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, "resting", "error")
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=2), max_steps=4000)
    broker.lookup = "found"
    real_cancel = broker.cancel_confirmed

    async def sticky(oid, wait=6.0, step=0.25):
        if oid == broker.lost:
            broker.cancels.append(oid)
            return {**dict(broker.orders[oid]), "status": "pending_cancel"}
        return await real_cancel(oid, wait, step)
    broker.cancel_confirmed = sticky
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=4000)
    closes = [o for o in broker.orders.values() if not o["opening"]]
    assert len(closes) == 1 and broker.lost in broker.cancels


@pytest.mark.asyncio
async def test_c4b_an_unknown_close_backs_off_its_lookups():
    """C4: while the close stays unknown the lookups run at the watcher's cadence
    (reprice_seconds), not in a tight loop."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, "resting", "error")
    calls = []
    real = broker.order_by_ref

    async def counted(ref):
        calls.append(clock.now())
        return await real(ref)
    broker.order_by_ref = counted
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.close - timedelta(seconds=30), max_steps=4000)
    window = [t for t in calls if t >= PLAN.close_deadline]
    span = max(1.0, (PLAN.close - timedelta(seconds=30) - PLAN.close_deadline).total_seconds())
    assert window and len(window) <= span / r.p.reprice_seconds + 2


@pytest.mark.asyncio
async def test_c6_a_lost_replacement_close_with_a_failing_lookup_is_unknown():
    """S5: the reprice path's lost-reply replacement (a close) with a failing lookup ends
    "unknown_state", never "rejected_on_reprice"."""
    from tests.test_qqq_resend_errors import UNKNOWN, _ScriptedBroker, _moving, _runner_1s
    from tests.test_qqq_fast_polling import START
    from tests.test_qqq_mid_rule import ENTRY_Q
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {k: UNKNOWN for k in range(2, 60)}, lookup=("error", None))
    r.broker = b
    first = r._entry_price(ENTRY_Q, SHORT, LONG, 0)
    work = await r._work_order(SHORT, LONG, 54, first, False, START + timedelta(seconds=9),
                               _moving(r), cancel_at_deadline=False)
    assert work["status"] == "unknown_state" and work["unresolved_ref"] == "R7"


@pytest.mark.asyncio
async def test_r8b_a_partial_ledger_with_a_failing_lookup_settles_open_and_closes():
    """B2. qty 2, the ledger holds 1, the ref lookup fails: the held spread is real
    exposure - settled OPEN (with an alert), closed at 15:50, the ref kept."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="error", listed=False)
    _order(broker, "o2")
    o = broker.orders["o2"]
    o.update(qty=2)
    _fill(broker, {**o, "qty": 1})                 # only 1 of 2 in the ledger
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        quantity=2, limit_credit=0.22,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1
    assert sess["data"]["entry_order"]["unresolved_ref"] == "r1"
    assert any("1 of 2 spreads" in m for m in r.alerts)
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
async def test_r8c_a_later_fill_is_folded_in_once_the_ref_resolves():
    """B2 fold: settled open at 1 of 2; the lookup then answers - the order had filled
    2 - so the extra spread is folded into the open position before the close."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="error", listed=False, ref_order="o2")
    _order(broker, "o2")
    broker.orders["o2"]["qty"] = 2
    _fill(broker, {**broker.orders["o2"], "qty": 1})
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        quantity=2, limit_credit=0.22,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert (await store.get_session(KEY, DAY))["data"]["open_qty"] == 1
    o = broker.orders["o2"]                         # the rest fills; Alpaca answers again
    o.update(status="filled", filled_qty="2", filled_avg_price="0.22",
             legs=[{"symbol": SHORT, "filled_avg_price": "0.44"},
                   {"symbol": LONG, "filled_avg_price": "0.22"}])
    broker.net[SHORT] -= 1
    broker.net[LONG] += 1
    broker.lookup = "found"
    await run_until(r, clock, PLAN.entry + timedelta(minutes=40), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == 2 and sess["data"]["entry_quantity"] == 2
    assert "unresolved_ref" not in sess["data"]["entry_order"]


@pytest.mark.asyncio
async def test_r10_a_found_entry_ref_whose_cancel_sticks_never_settles():
    """S5: an entry ref that is found but whose cancel is not confirmed keeps the day
    entering (it may still fill)."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="found", ref_order="o2", listed=False, sticky=True)
    _order(broker, "o2")
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG}, quantity=1,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert (await store.get_session(KEY, DAY))["status"] == "entering"


@pytest.mark.asyncio
@pytest.mark.parametrize("seen,want", [("liquidation", "error"), ("filled_before", "error"),
                                       (None, "skipped")])
async def test_r9b_a_traded_then_flat_entering_day_is_not_a_quiet_skip(seen, want):
    """S3: at 16:04 an entering day holding nothing is skipped quietly ONLY if nothing
    was ever held; a fill later removed (Alpaca's liquidation, or one booked on the entry
    order) is an error with an alert - never a vanished trading day."""
    clock = FakeClock(PLAN.close + timedelta(minutes=4))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="error", listed=False)
    if seen == "liquidation":
        broker.broker_fills = {SHORT: {"qty": 1, "price": 0.9, "filled_at": "x",
                                       "order_ids": ["liq"]}}
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG}, quantity=1,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1",
                                     "filled": 1 if seen == "filled_before" else 0})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r._after_close(r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == want
    assert any("flat now" in m for m in r.alerts) is (want == "error")


@pytest.mark.asyncio
async def test_r2_r8_alert_only_from_the_final_close_and_once():
    """The _entering_retry alert is gated on the final close: none at 11:00; exactly
    one from 15:50 however many retries follow."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _Recovery(feed, lookup="error", listed=False)
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG}, quantity=1,
                        entry_order={"status": "cancel_unconfirmed", "unresolved_ref": "r1"})
    await store.save(sess)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert not any("STILL unresolved" in m for m in r.alerts)
    clock.t = PLAN.final_close + timedelta(seconds=5)
    for _ in range(5):
        await r._resolve_interrupted_entry(await store.get_session(KEY, DAY))
    assert len([m for m in r.alerts if "STILL unresolved" in m]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [True, False])
async def test_e9_e11_a_partial_fill_on_the_cancel_is_booked_open(paused):
    """E9/E11 with a fill: the cancel's final state carries 1 of 2 filled -> open 1."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}

    class Partial(FakeBroker):
        async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
            o = self.orders[oid]
            self.cancels.append(oid)
            if o["opening"] and o["status"] == "new":
                o.update(status="canceled", filled_qty="1", filled_avg_price=str(o["price"]),
                         legs=[{"symbol": o["s"], "filled_avg_price": "0.44"},
                               {"symbol": o["l"], "filled_avg_price": "0.22"}])
                self.net[o["s"]] -= 1
                self.net[o["l"]] += 1
            return dict(o)
    broker = Partial(feed, fill_open=False)
    r = make(clock, feed, broker, max_contracts=2, entry_price="natural")
    if paused:
        async def is_paused():
            return clock.now() >= PLAN.entry + timedelta(seconds=25)
        r.entries_paused_fn = is_paused
        until = PLAN.entry + timedelta(seconds=50)
    else:
        until = AT_1501
    await run_until(r, clock, until, max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [True, False])
async def test_e10_e12_record_the_working_order_id(paused):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _Sticky(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    if paused:
        async def is_paused():
            return clock.now() >= PLAN.entry + timedelta(seconds=25)
        r.entries_paused_fn = is_paused
        until = PLAN.entry + timedelta(seconds=50)
    else:
        until = AT_1501
    await run_until(r, clock, until, max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    wid = sess["data"]["entry_order"].get("working_order_id")
    assert wid and wid in broker.orders and broker.orders[wid]["opening"]


@pytest.mark.asyncio
async def test_c1c_close_prelude_books_a_found_filled_ref_at_its_price():
    """S4, pinned at _close itself: an open day with close_unresolved_ref c1; the lookup
    finds that close FILLED @ 0.31 (not the last limit 0.25); the ledger is flat. _close
    books it at 0.31 with a known P&L - never an unpriced 'already flat'."""
    clock = FakeClock(PLAN.close_deadline + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _CloseLost(feed, "resting", "found")
    r = make(clock, feed, broker, entry_price="natural")
    sess = await store.create_session(KEY, DAY, status="open")
    ids = await store.open_leg_trades(KEY, SHORT, LONG, 1, 0.44, 0.22, clock.now())
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        trade_ids=ids, open_qty=1, entry_quantity=1, filled_credit=0.22,
                        close_unresolved_ref="c1",
                        closes=[{"stage": "final", "status": "unknown_state", "last_limit": 0.25,
                                 "unresolved_ref": "c1"}])
    await store.save(sess)
    broker.orders["c9"] = {"id": "c9", "status": "filled", "qty": 1, "price": 0.31,
                           "opening": False, "s": SHORT, "l": LONG, "filled_qty": "1",
                           "filled_avg_price": "0.31",
                           "legs": [{"symbol": SHORT, "filled_avg_price": "0.40"},
                                    {"symbol": LONG, "filled_avg_price": "0.09"}]}
    broker.lost = "c9"                              # the ref resolves to c9 (filled)
    sess = await store.get_session(KEY, DAY)
    out = await r._close(r.plan(DAY), sess, deadline=PLAN.close - timedelta(seconds=20),
                         cancel_at_deadline=False)
    sess = await store.get_session(KEY, DAY)
    assert out == "closed" and sess["status"] == "closed"
    assert sess["data"]["exit_debit"] == 0.31 and sess["realized_pnl"] is not None
    assert "close_unresolved_ref" not in sess["data"]
