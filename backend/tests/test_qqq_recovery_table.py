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
