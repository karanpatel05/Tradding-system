"""One case per row of ARCHITECT's QQQ order-recovery state machine (#154-core: the entry
and recovery rows E1-E16, E8b, R1-R12; the close rows are the ADR-0022 build, and the
close path here is byte-identical to main). Two state variables: ``held`` (the app
ledger) and ``U`` (data.unsettled: entry orders not known terminal). Each case asserts
its after-state and the invariants it touches:

I1 an error never removes an order from U; I2 the ledger is read before any decision;
I5 never ``entering`` with held > 0; I6 never ``skipped`` without held = 0, U empty and
no fill ever; I7 an entry order left in U at the close is alerted; I8 never two opening
orders working at once, and fills are booked at their own prices; I10 each condition
alerts once and every retry backs off."""
import asyncio
from datetime import datetime, time, timedelta

import pytest

from app.broker import alpaca_client as ac
from app.strategies.qqq_credit_spread.broker import mark_opening, spread_body
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

GOOD = {SHORT: {"bid": .44, "ask": .48, "mid": .46}, LONG: {"bid": .20, "ask": .22, "mid": .21}}
AT_1501 = datetime.combine(DAY, time(15, 1), PLAN.entry.tzinfo)
SIGNAL = {"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
          "short_strike": 650.0, "long_strike": 649.0}


def _fill(broker, o, n=None, short=0.50, long=0.20):
    """Order ``o`` now filled ``n`` (default all); the NEW part at short/long. Like
    Alpaca, the order's prices are cumulative averages over all its fills."""
    n = o["qty"] if n is None else n
    done = int(o.get("filled_qty") or 0)
    old = {x["symbol"]: float(x["filled_avg_price"]) for x in o.get("legs") or []}

    def avg(sym, px):
        return round((done * old.get(sym, px) + (n - done) * px) / n, 4)
    sp, lp = avg(o["s"], short), avg(o["l"], long)
    o.update(status="filled" if n >= o["qty"] else "partially_filled", filled_qty=str(n),
             filled_avg_price=str(round(sp - lp, 4)),
             legs=[{"symbol": o["s"], "filled_avg_price": str(sp)},
                   {"symbol": o["l"], "filled_avg_price": str(lp)}])
    sign = -1 if o["opening"] else 1
    broker.net[o["s"]] += sign * (n - done)
    broker.net[o["l"]] -= sign * (n - done)


class _U(FakeBroker):
    """A scripted Alpaca for the state machine.

    lose      the FIRST opening submit's reply is lost (ref r1); ``landed`` None (nothing
              landed) / "resting" / "filled" / "partial" (1 of its qty filled).
    resend    what a same-ref resend gets: "429" or "blocked" (a non-429 rejection, E8b).
    lookup    order_by_ref: "found" / "missing" / "error".
    sticky    opening cancels stay pending_cancel (unconfirmed).
    listed    the open-orders listing shows working orders (False: a stale listing)."""

    def __init__(self, feed, *, lose=False, landed=None, resend="429", lookup="found",
                 sticky=False, listed=True, fill_open=False, intents=True):
        super().__init__(feed, fill_open=fill_open)
        self.intents, self.entry_ids = intents, set()      # intents: Alpaca echoes them
        self.entry_coids = set()
        self.lose, self.landed, self.resend, self.lookup = lose, landed, resend, lookup
        self.sticky, self.listed = sticky, listed
        self.lost, self.lost_done, self.lookups, self.lost_at = None, False, [], None
        self.k = 0

    async def new_ref(self, opening, qty):
        """Like the real broker: the order-store ref before the POST (P5)."""
        self.k += 1
        return "r1" if (self.lose and not self.lost_done) else f"n{self.k}"

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if opening and self.lose and not self.lost_done:
            pass                                       # the first submit: lost below
        elif opening and kw.get("ref") == "r1":
            if self.resend == "blocked":
                return {"transmitted": False, "detail": "blocked: keys are not configured"}
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        if opening and self.lose and not self.lost_done:
            self.lost_done = True
            self.lost_at = self.feed.clock.now()
            if self.landed:
                out = await super().submit_spread(s, l, qty, price, opening)
                self.lost = out["order_id"]
                o = self.orders[self.lost]
                o["client_order_id"] = ac.tag("r1")
                if self.landed == "filled":
                    _fill(self, o)
                elif self.landed == "partial":
                    _fill(self, o, 1)
            return {"transmitted": False, "unknown_state": True, "ref": "r1",
                    "detail": "Alpaca HTTP 502; order state unknown"}
        return await super().submit_spread(s, l, qty, price, opening)

    async def order_by_ref(self, ref):
        self.lookups.append(ref)
        if self.lookup == "error":
            return "error", None
        if self.lookup == "found" and self.lost and ref == "r1":
            return "found", dict(self.orders[self.lost])
        return "missing", None

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        o = self.orders[oid]
        self.cancels.append(oid)
        if self.sticky and o["opening"] and o["status"] in ("new", "partially_filled"):
            return {**dict(o), "status": "pending_cancel"}
        if o["status"] in ("new", "partially_filled"):
            o["status"] = "canceled"
        return dict(o)

    async def working_orders(self, symbols):
        """Alpaca's listing shape: no "opening" key, legs with position_intent; marked
        by the real broker's mark_opening."""
        if not self.listed:
            return []
        out = []
        for o in self.orders.values():
            if o["status"] in ("new", "partially_filled") and {o["s"], o["l"]} & symbols:
                d = {k: v for k, v in o.items() if k not in ("opening", "legs")}
                d["legs"] = spread_body(o["s"], o["l"], o["qty"], o["price"],
                                        o["opening"])["legs"]
                if not self.intents:                   # CODE REVIEWER's probe shape
                    for leg in d["legs"]:
                        leg.pop("position_intent", None)
                out.append(mark_opening(d, self.entry_ids, self.entry_coids))
        return out


def _day(broker_kw=None, *, qty=1, natural=True):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _U(feed, **(broker_kw or {}))
    r = make(clock, feed, broker, max_contracts=qty,
             entry_price="natural" if natural else "mid")
    return clock, feed, broker, r


def _pause_at(r, clock, t):
    async def paused():
        return clock.now() >= t
    r.entries_paused_fn = paused


def _pause_after_loss(r, clock, broker, seconds=0.5):
    async def paused():
        return broker.lost_at is not None and \
            (clock.now() - broker.lost_at).total_seconds() >= seconds
    r.entries_paused_fn = paused


def _opening_live(broker):
    return [o for o in broker.orders.values()
            if o["opening"] and o["status"] in ("new", "partially_filled")]


async def _invariants(r, broker, row):
    """I5, I6, I8 and I10 on the saved row (the row-specific ones are asserted inline)."""
    sess = await store.get_session(KEY, DAY)
    d = sess["data"]
    held = min(max(0, -broker.net[SHORT]), max(0, broker.net[LONG]))
    if sess["status"] == "entering":                                  # I5
        assert held == 0, (row, "entering while holding", held)
    if sess["status"] == "skipped":                                   # I6
        assert held == 0 and not d.get("unsettled"), (row, d.get("unsettled"))
        assert not (d.get("entry_order") or {}).get("filled") and not d.get("entry_late_fills")
    assert len(_opening_live(broker)) <= 1, (row, "two opening orders working")   # I8
    dup = {m for m in r.alerts if r.alerts.count(m) > 1}              # I10
    assert not dup, (row, dup)
    return sess


# --- entry: an order whose reply was lost ----------------------------------------------
LOST = {   # row: (_U kwargs, qty, paused, expected status, open_qty, U refs)
    "E1": ({"landed": "filled", "lookup": "found"}, 1, True, "open", 1, []),
    "E2": ({"landed": "resting", "lookup": "found"}, 1, True, "skipped", None, []),
    "E2p": ({"landed": "partial", "lookup": "found"}, 2, True, "open", 1, []),
    "E3": ({"landed": None, "lookup": "missing"}, 1, True, "skipped", None, []),
    "E4": ({"landed": "resting", "lookup": "error", "listed": False}, 1, True,
           "entering", None, ["r1"]),
    "E5": ({"landed": "filled", "lookup": "found"}, 1, False, "open", 1, []),
    "E6": ({"landed": "resting", "lookup": "found"}, 1, False, "skipped", None, []),
    "E7": ({"landed": None, "lookup": "missing"}, 1, False, "skipped", None, []),
    "E8": ({"landed": "resting", "lookup": "error", "listed": False}, 1, False,
           "entering", None, ["r1"]),
    "E8b": ({"landed": "resting", "lookup": "error", "listed": False, "resend": "blocked"},
            1, False, "entering", None, ["r1"]),
    "E8b-found": ({"landed": "resting", "lookup": "found", "resend": "blocked",
                   "listed": False}, 1, False, "skipped", None, []),
    "E5p": ({"landed": "partial", "lookup": "found", "listed": False}, 2, False,
            "open", 1, []),
    "E13": ({"landed": "partial", "lookup": "error", "listed": False}, 2, False,
            "open", 1, ["r1"]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", list(LOST))
async def test_entry_reply_lost(row):
    kw, qty, paused, want, open_qty, refs = LOST[row]
    clock, feed, broker, r = _day({"lose": True, **kw}, qty=qty)
    if paused:
        _pause_after_loss(r, clock, broker)                          # inside the 1st backoff
        until_t = PLAN.entry + timedelta(seconds=90)
    else:
        until_t = AT_1501
    await run_until(r, clock, until_t, max_steps=4000)
    sess = await _invariants(r, broker, row)
    assert sess["status"] == want, (row, sess["reason"])
    if open_qty is not None:
        assert sess["data"]["open_qty"] == open_qty
    u = sess["data"].get("unsettled") or []
    assert [m["ref"] for m in u] == refs, (row, u)                    # I1: error keeps it
    landed = [o for o in broker.submits if o["opening"]]
    assert len(landed) <= 1, row                                      # never a 2nd order
    if want == "skipped" and broker.lost:
        assert broker.orders[broker.lost]["status"] == "canceled"     # cancel -> confirm
    if want == "skipped":
        assert ("paused" if paused else "entry_unfilled") in sess["reason"], sess["reason"]
    if row in ("E1", "E5"):                                           # I8: its own prices
        assert sess["data"]["filled_credit"] == 0.30
        assert sess["data"]["filled_credit_source"] == "fill"
    if want == "entering":
        assert any("state UNKNOWN" in m or "not settled" in m for m in r.alerts)
        assert len([m for m in r.alerts if "r1" in m and "UNKNOWN" in m]) <= 1   # I10
    if row == "E8b":
        assert "rejected" not in sess["reason"] and broker.lookups      # resolved, not dropped
    if row == "E13":                       # the partial is managed: the close sends held
        await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
        closes = [o for o in broker.submits if not o["opening"]]
        assert closes and closes[0]["qty"] == 1
        assert any("still unresolved at 15:50" in m for m in r.alerts)          # I7


# --- entry: the reply was ok, the cancel is or isn't confirmed --------------------------
OK = {   # row: (sticky, paused, partial fill before the cancel, expected status, open_qty)
    "E9": (False, True, False, "skipped", None),
    "E9p": (False, True, True, "open", 1),
    "E10": (True, True, False, "entering", None),
    "E10p": (True, True, True, "open", 1),
    "E11": (False, False, False, "skipped", None),
    "E11p": (False, False, True, "open", 1),
    "E12": (True, False, False, "entering", None),
    "E12p": (True, False, True, "open", 1),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", list(OK))
async def test_entry_reply_ok(row):
    sticky, paused, partial, want, open_qty = OK[row]
    clock, feed, broker, r = _day({"sticky": sticky}, qty=2 if partial else 1)
    if partial:
        broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    if paused:
        _pause_at(r, clock, PLAN.entry + timedelta(seconds=25))
        until = PLAN.entry + timedelta(seconds=60)
    else:
        until = AT_1501
    await run_until(r, clock, until, max_steps=4000)
    sess = await _invariants(r, broker, row)
    assert sess["status"] == want, (row, sess["reason"])
    if want == "skipped":
        assert ("paused" if paused else "unfilled_by_deadline") in sess["reason"], sess["reason"]
    if open_qty is not None:
        assert sess["data"]["open_qty"] == open_qty
    u = [m["id"] for m in sess["data"].get("unsettled") or []]
    assert u == (["o1"] if sticky else []), (row, u)
    if sticky:
        assert any("cancel NOT confirmed" in m for m in r.alerts)
    if paused:
        assert len([o for o in broker.submits if o["opening"]]) == 1   # E15: no new send


# --- E14 / E16: an open day with an entry order still unsettled -------------------------
@pytest.mark.asyncio
async def test_e14_e16_a_late_fill_is_folded_and_the_close_sends_the_ledger():
    """E12 with 1 of 2 held -> open 1 (I5); the order keeps being cancelled every
    U_RETRY s (E16); its last spread fills at 15:20 and the cancel then confirms: the
    fill is folded at its own price (E14) and the 15:50 close sends 2."""
    clock, feed, broker, r = _day({"sticky": True}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    await run_until(r, clock, AT_1501, max_steps=4000)
    sess = await _invariants(r, broker, "E14")
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1
    n0 = broker.cancels.count("o1")
    await run_until(r, clock, datetime.combine(DAY, time(15, 20), PLAN.entry.tzinfo),
                    max_steps=4000)
    assert broker.cancels.count("o1") - n0 >= 30                     # ~every 30 s (E16)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)     # the rest fills
    broker.sticky = False
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    sess = await _invariants(r, broker, "E14")
    assert sess["data"]["open_qty"] == 2 and sess["data"]["entry_quantity"] == 2
    assert not sess["data"].get("unsettled")
    assert any("filled late" in m for m in r.alerts)
    legs = {t.symbol: t for t in await trades()}
    assert legs[SHORT].quantity == 2
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    closes = [o for o in broker.submits if not o["opening"]]
    assert closes[0]["qty"] == 2
    assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
async def test_e16_an_entry_order_never_confirmed_holds_the_day_to_expiry():
    """E16 with the #154-core exception to I7 (ARCHITECT, 2026-12-17): the entry cancel
    never confirms. main's _close (#159, C11) sends no close while a listed order's
    cancel is unconfirmed, so the held spread goes to expiry with the close_blocked
    alert; the entry side keeps retrying the cancel until 16:00, the I7 alerts fire
    once each, and the 16:04 path classifies the day. (The full I7 - a close for what
    is held - is the ADR-0022 build.)"""
    clock, feed, broker, r = _day({"sticky": True}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    await run_until(r, clock, PLAN.final_close, max_steps=12000)
    n_1550 = broker.cancels.count("o1")
    await run_until(r, clock, PLAN.close - timedelta(seconds=1), max_steps=12000)
    assert broker.cancels.count("o1") - n_1550 >= 10              # still retried to 16:00
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=12000)
    sess = await _invariants(r, broker, "E16")
    assert not [o for o in broker.submits if not o["opening"]]     # no close sent
    assert len([m for m in r.alerts if "is not confirmed" in m]) == 1   # close_blocked
    assert len([m for m in r.alerts if "still unresolved at 15:50" in m]) == 1
    assert len([m for m in r.alerts if "still unresolved after the close" in m]) == 1
    assert sess["status"] == "error" and "still open after the close" in sess["reason"]


# --- E15: paused, an opening send is due -------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "backoff"])
async def test_e15_paused_never_transmits_an_opening_order(when):
    clock, feed, broker, r = _day({"lose": when == "backoff", "landed": None,
                                   "lookup": "missing"})
    if when == "before":
        _pause_at(r, clock, PLAN.entry)
    else:
        _pause_after_loss(r, clock, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=4000)
    assert not [o for o in broker.submits if o["opening"]]
    if when == "before":                     # paused from the start: no row, no order
        assert await store.get_session(KEY, DAY) is None
        return
    sess = await _invariants(r, broker, "E15")
    assert sess["status"] == "skipped" and "paused" in sess["reason"]


# --- P5: the in-flight ref is durable before the backoff ---------------------------------
@pytest.mark.asyncio
async def test_p5_a_lost_ref_is_saved_before_the_resend_backoff():
    """A stop during _send's backoff must not lose the ref: it is in U (saved) the
    moment the reply is lost, so a restart with a stale listing finds it by ref."""
    clock, feed, broker, r = _day({"lose": True, "landed": "resting", "lookup": "error",
                                   "listed": False})
    seen = {}
    real_sleep = clock.sleep

    async def spy(seconds):
        if broker.lost_done and "u" not in seen:
            seen["u"] = (await store.get_session(KEY, DAY))["data"].get("unsettled")
        await real_sleep(seconds)
    clock.sleep = spy
    await r.startup()
    await r.step()
    assert [m["ref"] for m in seen["u"]] == ["r1"]


# --- recovery of an entering day (startup, or a later step) -----------------------------
def _order(broker, oid, *, qty=1, ref=None):
    broker.orders[oid] = {"id": oid, "status": "new", "qty": qty, "price": 0.22,
                          "opening": True, "s": SHORT, "l": LONG, "filled_qty": "0",
                          "legs": [], **({"client_order_id": ac.tag(ref)} if ref else {})}
    return broker.orders[oid]


async def _entering(u, **data):
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal=SIGNAL, quantity=data.pop("quantity", 1), limit_credit=0.22,
                        unsettled=u, **data)
    await store.save(sess)


RECOVERY = {   # row: (_U kwargs, orders {id: (fill n, ref)}, U, quantity, expected, open_qty)
    "R1": ({}, {"o1": (0, None)}, [{"id": "o1"}], 1, "skipped", None),
    "R2": ({"sticky": True}, {"o1": (0, None)}, [{"id": "o1"}], 1, "entering", None),
    "R2p": ({"sticky": True}, {"o1": (1, None)}, [{"id": "o1"}], 2, "open", 1),
    "R3": ({"listed": False}, {"o1": (0, None)}, [{"id": "o1"}], 1, "skipped", None),
    "R3-adopt": ({}, {"o1": (0, None)}, [], 1, "skipped", None),
    "R4": ({"listed": False, "lookup": "found"}, {"o2": (0, "r1")}, [{"ref": "r1"}], 1,
           "skipped", None),
    "R5": ({"lookup": "found", "listed": False}, {"o2": (1, "r1")}, [{"ref": "r1"}], 1,
           "open", 1),
    "R6": ({"lookup": "missing"}, {}, [{"ref": "r1", "sent_at": PLAN.entry.isoformat()}], 1,
           "skipped", None),
    # Without the time of its request it may still land: it counts from this first look.
    "R6-new": ({"lookup": "missing"}, {}, [{"ref": "r1"}], 1, "entering", None),
    "R7": ({"lookup": "error", "listed": False}, {"o2": (1, "r1")}, [{"ref": "r1"}], 1,
           "open", 1),
    "R8": ({"lookup": "error", "listed": False}, {"o2": (1, "r1")}, [{"ref": "r1"}], 2,
           "open", 1),
    "R8-listed": ({"lookup": "error"}, {"o2": (0, "r1")}, [{"ref": "r1"}], 1, "skipped",
                  None),
    "R8b": ({"lookup": "error", "listed": False}, {"o2": (0, "r1")}, [{"ref": "r1"}], 1,
            "entering", None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", list(RECOVERY))
async def test_recovery_of_an_entering_day(row):
    kw, orders, u, quantity, want, open_qty = RECOVERY[row]
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, **kw)
    for oid, (n, ref) in orders.items():
        o = _order(broker, oid, qty=quantity, ref=ref)
        if ref:
            broker.lost = oid
        if n:
            _fill(broker, o, n)
    await _entering([{"id": None, "ref": None, "side": "entry", **m} for m in u],
                    quantity=quantity)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await _invariants(r, broker, row)
    assert sess["status"] == want, (row, sess["reason"])
    if open_qty is not None:
        assert sess["data"]["open_qty"] == open_qty
        if row not in ("R7", "R8"):                            # I8: found -> its prices
            assert sess["data"]["filled_credit"] == 0.30
    if row in ("R1", "R3", "R3-adopt", "R4", "R8-listed"):     # cancelled first
        assert broker.orders[next(iter(orders))]["status"] == "canceled"
    if row in ("R7", "R8", "R8b"):                             # I1: error keeps it in U
        assert [m["ref"] for m in sess["data"]["unsettled"]] == ["r1"]
    if want == "entering":
        assert any("not settled" in m for m in r.alerts) == (row != "R6-new")
    if row == "R2p":
        assert len([m for m in r.alerts if "still unresolved" in m]) == 1     # I7, once
    if want == "open" and row == "R2p":
        # The #154-core exception to I7: the entry cancel stays unconfirmed, so main's
        # _close (C11) sends no close; the 16:04 path classifies the held day.
        await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
        assert not [o for o in broker.submits if not o["opening"]]
        assert (await store.get_session(KEY, DAY))["status"] == "error"
    elif want == "open":                                       # managed to the close
        await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
        assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
async def test_r2_r8b_retries_back_off_and_alert_once():
    """I10: an entering day that can't settle backs off between retries, logs at most
    once a minute, alerts once when it starts and once at 15:50."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    start = clock.now()
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    span = (clock.now() - start).total_seconds()
    assert len(broker.lookups) <= span / r.p.reprice_seconds + 2     # backed off
    assert len([m for m in r.alerts if m.endswith("the day stays entering")]) == 1
    assert len([m for m in r.alerts if "STILL unresolved" in m]) == 1
    assert len([j for j in r.journal if "not settled yet" in j]) <= span / 60 + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case,want", [
    ("nothing", "skipped"),          # R9: U empty after the lookups, nothing ever held
    ("error", "error"),              # R9b: lookups still failing -> error, never skipped
    ("found-filled", "error"),       # R9b -> R11: a fill found, flat now, no liquidation
    ("liquidated", "closed"),        # R10: Alpaca liquidated it -> booked broker close
    ("broker-unreadable", "error"),  # the activities can't be read: never a quiet skip
])
async def test_r9_r9b_r10_an_entering_day_after_the_close(case, want):
    clock = FakeClock(PLAN.close + timedelta(minutes=4))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error" if case == "error" else "found", listed=False)
    o = _order(broker, "o2", ref="r1")
    broker.lost = "o2"
    o["status"] = "expired"
    if case in ("found-filled", "liquidated"):
        _fill(broker, o, 1)
        broker.net = {SHORT: 0, LONG: 0}                              # flat now
    if case == "liquidated":
        broker.liquidate(qty=1, short_px=0.14, long_px=0.06)
    if case == "broker-unreadable":
        broker.broker_fills = RuntimeError("activities unreadable")
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r._after_close(r.plan(DAY))
    sess = await _invariants(r, broker, case)
    assert sess["status"] == want, (case, sess["reason"])
    if want == "error":
        assert any(sess["reason"] in m for m in r.alerts)
    if case == "liquidated":                       # sold 0.30, Alpaca bought back 0.08
        assert sess["realized_pnl"] == pytest.approx(22.0)
    assert not any("still open after the close" in m for m in r.alerts)


@pytest.mark.asyncio
@pytest.mark.parametrize("killed", [True, False])
async def test_r11_a_found_fill_on_a_flat_ledger_is_never_a_quiet_skip(killed):
    """R11: the found order filled, then the position was flattened (the kill switch's
    flatten) while the day was entering: error + alert, never skipped."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="found", listed=False)
    o = _order(broker, "o2", ref="r1")
    broker.lost = "o2"
    _fill(broker, o, 1)
    if killed:
        broker.net = {SHORT: 0, LONG: 0}
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await _invariants(r, broker, "R11")
    assert sess["status"] == ("error" if killed else "open")
    if killed:
        assert any("flat now" in m for m in r.alerts)


@pytest.mark.asyncio
@pytest.mark.parametrize("filled", [False, True])
async def test_r12_a_stale_entering_row_goes_through_r9b(filled):
    """R12: yesterday's entering row seen at today's start is never a quiet 'closed'."""
    clock = FakeClock(PLAN.entry + timedelta(days=1))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="found", listed=False)
    o = _order(broker, "o2", ref="r1")
    broker.lost = "o2"
    o["status"] = "expired"
    if filled:
        o.update(status="filled", filled_qty="1", filled_avg_price="0.3", legs=[])
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == ("error" if filled else "skipped"), sess["reason"]
    if filled:
        assert any("flat now" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_e9_a_paused_cancel_fill_is_booked_at_its_own_price():
    """I8: E9 with the whole order filled on the cancel - booked at the fill (0.30), not
    at the limit."""
    clock, feed, broker, r = _day()
    real = broker.cancel_confirmed

    async def cancel(oid, wait=6.0, step=0.25):
        _fill(broker, broker.orders[oid])
        return await real(oid, wait, step)
    broker.cancel_confirmed = cancel
    _pause_at(r, clock, PLAN.entry + timedelta(seconds=25))
    await run_until(r, clock, PLAN.entry + timedelta(seconds=60), max_steps=4000)
    sess = await _invariants(r, broker, "E9-fill")
    assert sess["status"] == "open" and sess["data"]["filled_credit"] == 0.30


# --- the #154-core re-check: one case per confirmed finding ------------------------------
class _KillMidPost(_U):
    """Refs come from new_ref (saved before the POST). The first opening POST lands
    (tagged with its ref) and the worker is stopped before the reply is handled."""
    def __init__(self, feed, **kw):
        super().__init__(feed, **kw)
        self.k, self.by_ref = 0, {}

    async def new_ref(self, opening, qty):
        self.k += 1
        return f"p{self.k}"

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        out = await FakeBroker.submit_spread(self, s, l, qty, price, opening)
        if kw.get("ref"):
            self.orders[out["order_id"]]["client_order_id"] = ac.tag(kw["ref"])
            self.by_ref[kw["ref"]] = out["order_id"]
        if opening and self.k == 1:
            raise asyncio.CancelledError                # stopped mid-POST
        return out

    async def order_by_ref(self, ref):
        self.lookups.append(ref)
        if ref in self.by_ref:
            return "found", dict(self.orders[self.by_ref[ref]])
        return "missing", None


@pytest.mark.asyncio
async def test_p5_a_stop_mid_post_leaves_a_ref_recovery_finds():
    """P5/I6: the ref is in U before the POST; a stop while it is in flight, then a
    restart with a stale listing, finds the landed order by its ref and cancels it -
    never a skip with an order resting unmanaged."""
    clock, feed, _, r = _day()
    broker = _KillMidPost(feed, listed=False)
    r.broker = broker
    await r.startup()
    with pytest.raises(asyncio.CancelledError):
        await r.step()
    sess = await store.get_session(KEY, DAY)
    assert [m["ref"] for m in sess["data"]["unsettled"]] == ["p1"]
    r2 = make(clock, feed, broker, entry_price="natural")
    await r2.startup()
    assert broker.orders["o1"]["status"] == "canceled" and "p1" in broker.lookups
    sess = await _invariants(r2, broker, "P5-kill")
    assert sess["status"] == "skipped"


@pytest.mark.asyncio
async def test_r7_a_limit_booked_open_is_repriced_once_the_fill_is_read():
    """I8: R7 opens at the limit (its fill can't be read); once the lookup answers, the
    booking moves to the order's own prices."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    o = _order(broker, "o2", ref="r1")
    broker.lost = "o2"
    _fill(broker, o, 1)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["filled_credit"] == 0.22
    assert sess["data"]["filled_credit_source"] == "limit"
    broker.lookup = "found"
    await run_until(r, clock, PLAN.entry + timedelta(minutes=32), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["filled_credit"] == pytest.approx(0.30)
    assert sess["data"]["filled_credit_source"] == "fill"
    legs = {t.side: t.entry_price for t in await trades()}
    assert legs == {"sell": pytest.approx(0.50), "buy": pytest.approx(0.20)}


def _e12p(sticky=True):
    clock, feed, broker, r = _day({"sticky": sticky}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_e14_a_late_tranche_is_booked_at_its_own_price():
    """I8: Alpaca's averages are cumulative; the late spread is booked at ITS price."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)      # this one: 0.40
    broker.sticky = False
    await run_until(r, clock, AT_1501 + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == 2
    assert sess["data"]["filled_credit"] == pytest.approx(0.35)       # (0.30 + 0.40) / 2
    legs = {t.side: t.entry_price for t in await trades()}
    assert legs["sell"] == pytest.approx(0.55)


@pytest.mark.asyncio
async def test_i7_the_first_close_waits_for_an_entry_recheck():
    """I7: the rest of the entry order fills just before 15:50; the close is not sent
    until the entry side re-checked U, so the close books every spread it sends."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=8), max_steps=8000)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    # A real cancel waits seconds, so the next scheduled re-check can fall after 15:50.
    r._u_next[str(DAY)] = PLAN.final_close + timedelta(seconds=12)
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    closes = [o for o in broker.submits if not o["opening"]]
    assert closes[0]["qty"] == 2 and sess["data"]["entry_quantity"] == 2
    assert sess["status"] == "closed"
    assert all(t.quantity == 2 for t in await trades())


@pytest.mark.asyncio
async def test_e13_e14_a_late_fill_the_ledger_shows_is_folded_without_a_read():
    """I2/E14: the ref can't be read but the ledger shows the late spread: it joins the
    position at the limit, and is re-priced once the order is read."""
    clock, feed, broker, r = _day({"lose": True, "landed": "partial", "lookup": "error",
                                   "listed": False}, qty=2)
    await run_until(r, clock, AT_1501, max_steps=4000)
    assert (await store.get_session(KEY, DAY))["data"]["open_qty"] == 1
    _fill(broker, broker.orders[broker.lost], 2, short=0.60, long=0.20)
    await run_until(r, clock, AT_1501 + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == 2
    assert sess["data"]["filled_credit_source"] == "limit"
    broker.lookup = "found"
    await run_until(r, clock, AT_1501 + timedelta(minutes=4), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["filled_credit_source"] == "fill"
    assert sess["data"]["filled_credit"] == pytest.approx(0.35)
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    assert [o["qty"] for o in broker.submits if not o["opening"]][0] == 2


@pytest.mark.asyncio
async def test_e14_r10_a_liquidation_and_a_late_fill_are_both_booked():
    """The ledger nets Alpaca's liquidation against a late fill (1 - 1 = 0): both are
    still booked - the fill grows the position, the close books Alpaca's part."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, datetime.combine(DAY, time(15, 46), PLAN.entry.tzinfo),
                    max_steps=8000)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=0)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_quantity"] == 2
    assert (sess["data"].get("broker_liquidation") or {}).get("qty") == 1
    assert [o["qty"] for o in broker.submits if not o["opening"]] == [1]
    assert sess["status"] == "closed"


@pytest.mark.asyncio
async def test_r11_a_partly_liquidated_flat_day_is_an_error_for_the_rest():
    """R10/R11: 2 filled, Alpaca liquidated 1, the other was flattened elsewhere: the 1
    is booked as Alpaca's, the day is an error for the rest - never 'already flat'."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="found", listed=False)
    o = _order(broker, "o2", qty=2, ref="r1")
    broker.lost = "o2"
    _fill(broker, o, 2)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=0)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}], quantity=2)
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "no fill found" in sess["reason"]
    assert any("no fill found" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_e16_an_outage_during_the_recheck_alerts_once():
    """I10: Alpaca reads fail for 20 min while an entry order is in U: no step fails,
    one alert after the watcher's 3 min."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    n0 = len(r.alerts)
    broker.transient_fails = 10**6
    await run_until(r, clock, AT_1501 + timedelta(minutes=20), max_steps=4000)
    new = r.alerts[n0:]
    assert len(new) == 1 and "cannot reach Alpaca" in new[0]


@pytest.mark.asyncio
async def test_e16_a_paused_worker_keeps_rechecking_until_the_after_close_alert():
    """E16/I7 with Pause: the manage-only worker does not return at 15:50 while an entry
    order is in U; it returns only after the after-close check, which alerts (here the
    day is held: the #154-core exception to I7, see the test above)."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    await asyncio.wait_for(r.run_forever(manage_only=True), 120)
    assert clock.now() >= PLAN.close + timedelta(minutes=4)
    assert (await store.get_session(KEY, DAY))["status"] not in ("open", "closing")
    assert any("still unresolved after the close" in m for m in r.alerts)
    assert any("still unresolved at 15:50" in m for m in r.alerts)


# --- CODE REVIEWER on #154-core (c2f8d4c) -------------------------------------------------
@pytest.mark.asyncio
async def test_rev1_a_late_fill_survives_a_failed_ledger_read():
    """Blocking 1 (E14/I2): the re-check that reads o1's late fill then fails its ledger
    read. The fill is kept and folded on a later pass - the close sends and books 2."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    real = broker.leg_quantities
    failed = {"n": 0}

    async def once(s, l):
        if not failed["n"]:
            failed["n"] = 1
            import httpx
            raise httpx.ConnectTimeout("Alpaca connect timed out")
        return await real(s, l)
    broker.leg_quantities = once
    await run_until(r, clock, AT_1501 + timedelta(minutes=3), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert failed["n"] and not sess["data"].get("unsettled")
    assert sess["data"]["entry_quantity"] == 2 and sess["data"]["open_qty"] == 2
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    assert [o["qty"] for o in broker.submits if not o["opening"]][0] == 2
    assert (await store.get_session(KEY, DAY))["status"] == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("intents", [True, False])
async def test_rev2_an_entry_fill_is_never_booked_as_a_close_fill(intents):
    """Blocking 2: qty 3, 2 filled, o1's cancel stuck past 15:50 (the I7 exception);
    Alpaca liquidates 1 at 15:45:30; o1's cancel then confirms. The entry side folds
    o1 and the close books Alpaca's part - o1 is never booked as a close."""
    clock, feed, broker, r = _day({"sticky": True, "intents": intents}, qty=3)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 2)
    await run_until(r, clock, datetime.combine(DAY, time(15, 45, 30), PLAN.entry.tzinfo),
                    max_steps=8000)
    assert (await store.get_session(KEY, DAY))["data"]["open_qty"] == 2
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=1)
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=1), max_steps=8000)
    broker.sticky = False
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert not [c for c in sess["data"].get("closes") or [] if c.get("status") == "filled_found"]
    assert (sess["data"].get("broker_liquidation") or {}).get("qty") == 1
    assert sess["status"] == "closed"


@pytest.mark.asyncio
async def test_rev2_the_listing_marks_entry_orders_from_their_legs(monkeypatch):
    """Real listings carry no "opening" key: the broker marks an order whose legs are
    *_to_open, and leaves a close (*_to_close) unmarked."""
    from app.broker import ledger
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker

    async def listing():
        return ([{"id": "e1", "legs": spread_body(SHORT, LONG, 1, .3, True)["legs"]},
                 {"id": "c1", "legs": spread_body(SHORT, LONG, 1, .2, False)["legs"]}],
                {"e1", "c1"})
    monkeypatch.setattr(ledger, "app_open_orders", listing)
    out = await AlpacaSpreadBroker.working_orders(object.__new__(AlpacaSpreadBroker),
                                                  {SHORT, LONG})
    assert {o["id"]: o["opening"] for o in out} == {"e1": True, "c1": False}


@pytest.mark.asyncio
async def test_rev2_without_position_intent_the_runner_s_entry_ids_mark_it(monkeypatch):
    """CODE REVIEWER's probe shape: Alpaca echoes NO position_intent. The runner's known
    entry ids (U, the entry record) still mark the entry order; a close stays unmarked."""
    from app.broker import ledger
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker

    def bare(oid):
        return {"id": oid, "legs": [{"symbol": SHORT}, {"symbol": LONG}]}

    async def listing():
        return [bare("e1"), bare("c1")], {"e1", "c1"}
    monkeypatch.setattr(ledger, "app_open_orders", listing)
    b = AlpacaSpreadBroker("qqq_test")
    r = make(FakeClock(PLAN.entry), FakeFeed(FakeClock(PLAN.entry), day_bars()), b)
    r._share_entry_ids({"status": "open", "data": {"unsettled": [{"id": "e1"}]}})
    out = await b.working_orders({SHORT, LONG})
    assert {o["id"]: o["opening"] for o in out} == {"e1": True, "c1": False}


@pytest.mark.asyncio
async def test_rev3_a_replaced_order_leaves_u_at_once():
    """Should-fix 3: an entry re-priced every few seconds never piles up in the saved
    U - a confirmed-terminal old order is removed as soon as it is replaced."""
    clock, feed, broker, r = _day()
    real = feed.option_quotes

    async def flicker(occs, expiry, max_age=30.0):
        if [o for o in broker.submits if o["opening"]]:
            feed.quotes[SHORT]["bid"] = .45 if feed.quotes[SHORT]["bid"] == .44 else .44
        return await real(occs, expiry, max_age)
    feed.option_quotes = flicker
    sizes = []
    real_sleep = clock.sleep

    async def spy(seconds):
        sess = await store.get_session(KEY, DAY)
        if sess:
            sizes.append(len(sess["data"].get("unsettled") or []))
        await real_sleep(seconds)
    clock.sleep = spy
    await r.startup()
    _pause_at(r, clock, PLAN.entry + timedelta(minutes=3))
    await r.step()
    assert len([o for o in broker.submits if o["opening"]]) >= 5      # it did re-price
    assert max(sizes) <= 2


@pytest.mark.asyncio
async def test_rev4_an_entering_day_is_quiet_through_an_outage():
    """Should-fix 4 (I10): Alpaca reads fail for 20 min on an entering day: no step
    fails; one alert after 3 min (plus the one 'not settled' alert)."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=31), max_steps=400)
    n0 = len(r.alerts)
    broker.transient_fails = 10**6
    await run_until(r, clock, PLAN.entry + timedelta(minutes=51), max_steps=4000)
    new = r.alerts[n0:]
    assert len(new) == 1 and "cannot reach Alpaca" in new[0]


@pytest.mark.asyncio
async def test_rev5_m23_an_open_day_never_adopts_a_close_order():
    """M23: on an open day the entry re-check refreshes only its own orders: a resting
    close order on the same legs is neither cancelled nor put into U."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    broker.orders["c1"] = {"id": "c1", "status": "new", "qty": 1, "price": 0.25,
                           "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0",
                           "legs": []}
    sess = await store.get_session(KEY, DAY)
    await r._reconcile_entry(sess, r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert "c1" not in broker.cancels
    assert [m["id"] for m in sess["data"]["unsettled"]] == ["o1"]


@pytest.mark.asyncio
async def test_rev5_m25_a_paused_worker_outlives_a_1550_close_while_u_has_an_order():
    """M25: the 15:50 close fills (the entry order is not listed, so nothing blocks
    it) and the day is closed - but an entry order is still in U: the manage-only
    worker keeps re-checking it and returns only after the after-close alert."""
    clock, feed, broker, r = _day({"sticky": True, "listed": False}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    await run_until(r, clock, AT_1501, max_steps=4000)
    n_1550 = {}
    real = broker.cancel_confirmed

    async def counting(oid, wait=6.0, step=0.25):
        if clock.now() >= PLAN.final_close + timedelta(minutes=1):
            n_1550[oid] = n_1550.get(oid, 0) + 1
        return await real(oid, wait, step)
    broker.cancel_confirmed = counting
    await asyncio.wait_for(r.run_forever(manage_only=True), 120)
    assert clock.now() >= PLAN.close + timedelta(minutes=4)
    assert n_1550.get("o1", 0) >= 5                       # re-checked after the close
    assert any("still unresolved after the close" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_rev5_m26_a_leg_once_held_then_flat_is_never_a_quiet_skip():
    """M26 (R11): while U is unresolved the ledger showed a leg (one side filled); it
    then goes flat and the ref is confirmed missing: error + alert, never skipped."""
    clock = FakeClock(PLAN.entry + timedelta(minutes=30))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    broker.net = {SHORT: -1, LONG: 0}                            # one leg showed
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    assert (await store.get_session(KEY, DAY))["data"].get("entry_ever_held")
    broker.net = {SHORT: 0, LONG: 0}
    broker.lookup = "missing"
    await run_until(r, clock, PLAN.entry + timedelta(minutes=32), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and any("flat now" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_r9c_an_unreadable_ref_after_the_close_with_a_liquidation_is_an_error():
    """R9c: the ref still can't be read after the close, and Alpaca liquidation fills
    exist: error + alert (state unknown), never a guessed R10 booking."""
    clock = FakeClock(PLAN.close + timedelta(minutes=4))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=0)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r._after_close(r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "state unknown after the close" in sess["reason"]
    assert not sess["data"].get("broker_liquidation") and not await trades()
    assert len([m for m in r.alerts if "r1" in m]) == 1


@pytest.mark.asyncio
async def test_r12_a_stale_entering_row_with_legs_held_books_nothing_today():
    """R12 with legs still held on a later start: main's 'legs still held' error, and no
    leg records booked today for an earlier day's entry."""
    clock = FakeClock(PLAN.entry + timedelta(days=1))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="missing", listed=False)
    broker.net = {SHORT: -1, LONG: 1}
    await _entering([{"id": None, "ref": "r1", "side": "entry"}])
    r = make(clock, feed, broker, entry_price="natural")
    await r.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "legs still held" in sess["reason"]
    assert not await trades()


# --- CODE REVIEWER on #154-core (a9b19bf) -------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["after_cancel", "recheck_fails"])
async def test_rev6_a_blocked_entry_order_filling_unlisted_is_never_a_close(how):
    """Blocking 1: close_blocked is the entry order o1 (the I7 exception). o1 fills (so
    it drops off the listing) right after the re-check's still-pending cancel, or while
    the re-check fails: the close path does not run until the entry side settled o1,
    so its fill is folded (+$20 truth), never booked as a close fill."""
    import httpx
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=5), max_steps=8000)
    assert ((await store.get_session(KEY, DAY))["data"].get("close_blocked") or {}).get("id") == "o1"
    if how == "after_cancel":
        real = broker.cancel_confirmed
        armed = {"on": True}

        async def cancel(oid, wait=6.0, step=0.25):
            out = await real(oid, wait, step)
            if armed["on"] and oid == "o1":
                armed["on"] = False
                _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
                broker.sticky = False
            return out
        broker.cancel_confirmed = cancel
    else:
        _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
        broker.sticky = False
        real_list = broker.working_orders
        calls = {"n": 0}

        async def flaky(symbols):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectTimeout("429")
            return await real_list(symbols)
        broker.working_orders = flaky
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert not [c for c in sess["data"].get("closes") or [] if "o1" in (c.get("order_ids") or [])]
    assert sess["data"]["entry_quantity"] == 2
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(20.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_rev7_a_one_off_after_close_failure_is_retried_the_same_evening(held):
    """Blocking 2 (N13/N14): the after-close entry check fails once at 16:05. It is
    retried after a back-off - the day is settled that evening (held: the 16:04
    handling runs and alerts), never left 'entering' overnight."""
    import httpx
    clock = FakeClock(PLAN.close + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed)
    o = _order(broker, "o1")
    if held:
        _fill(broker, o)
    else:
        o["status"] = "expired"
    await _entering([{"id": "o1", "ref": None, "side": "entry"}])
    real = broker.working_orders
    failed = {"n": 0}

    async def once(symbols):
        if not failed["n"]:
            failed["n"] = 1
            raise httpx.ConnectTimeout("Alpaca connect timed out")
        return await real(symbols)
    broker.working_orders = once
    r = make(clock, feed, broker, entry_price="natural")
    await r.step()                                  # fails once: a short back-off only
    assert failed["n"] == 1 and clock.now() < PLAN.close + timedelta(minutes=10)
    assert (await store.get_session(KEY, DAY))["status"] == "entering"
    await r.step()                                  # retried the same evening
    sess = await store.get_session(KEY, DAY)
    if held:
        assert sess["status"] in ("error", "expiry_pending")
        assert any("after the close" in m for m in r.alerts)
    else:
        assert sess["status"] == "skipped"


@pytest.mark.asyncio
async def test_rev8_a_replaced_order_s_partial_fill_keeps_its_price_after_a_stop():
    """Should-fix 3: o1 fills 1 of 2 at 0.30 and is replaced; the worker stops before
    _work_order returns. o1 stayed in U (it had a fill), so the restart books that
    spread at its own 0.30, not at the limit."""
    import asyncio
    clock, feed, broker, r = _day(qty=2)
    real_q = feed.option_quotes

    async def rising(occs, expiry, max_age=30.0):
        if [o for o in broker.submits if o["opening"]]:
            feed.quotes[SHORT]["bid"] = round(feed.quotes[SHORT]["bid"] + 0.01, 2)
        return await real_q(occs, expiry, max_age)
    feed.option_quotes = rising
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    real_submit = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        out = await real_submit(s, l, qty, price, opening, **kw)
        if opening and len([o for o in broker.submits if o["opening"]]) == 2:
            raise asyncio.CancelledError                       # stopped after the replace
        return out
    broker.submit_spread = submit
    await r.startup()
    with pytest.raises(asyncio.CancelledError):
        await r.step()
    assert any(m["id"] == "o1" for m in (await store.get_session(KEY, DAY))["data"]["unsettled"])
    broker.submit_spread = real_submit
    r2 = make(clock, feed, broker, max_contracts=2, entry_price="natural")
    await r2.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1
    assert sess["data"]["filled_credit"] == pytest.approx(0.30)
    assert sess["data"]["filled_credit_source"] == "fill"


@pytest.mark.asyncio
async def test_rev9_n08_a_blocked_15_50_close_still_lets_a_late_fill_fold():
    """N08: the 15:50 close was blocked (final_close done, but NO close order sent):
    a late entry fill still folds - the close then sends and books 2."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=5), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert (sess["data"].get("final_close") or {}).get("done") and not sess["data"].get("closes")
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_quantity"] == 2
    assert [o["qty"] for o in broker.submits if not o["opening"]][0] == 2


@pytest.mark.asyncio
async def test_rev9_n09_no_fold_after_a_close_order_was_sent():
    """N09: once a close ORDER is sent, a late entry fill is not folded into the
    position (the close is already working for the old quantity) - it is alerted once."""
    clock, feed, broker, r = _day({"sticky": True, "listed": False}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    await run_until(r, clock, AT_1501, max_steps=4000)
    feed.quotes[SHORT]["mid"] = 0.60                               # the close rests
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=30), max_steps=8000)
    assert (await store.get_session(KEY, DAY))["data"].get("closes")
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    # (the 15:50 close's chase holds its step to 15:55, as on main)
    await run_until(r, clock, PLAN.close - timedelta(seconds=20), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_quantity"] == 1
    assert len([m for m in r.alerts if "after the close began" in m]) == 1


@pytest.mark.asyncio
async def test_rev9_n07_a_close_order_s_block_is_not_cleared_by_the_entry_side():
    """N07: close_blocked names a CLOSE order; the entry side settling its own order
    never clears it (only the blocking entry order's id does)."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, AT_1501, max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    sess["data"]["close_blocked"] = {"id": "c9"}
    await store.save(sess)
    broker.sticky = False
    await r._reconcile_entry(await store.get_session(KEY, DAY), r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert not sess["data"].get("unsettled")
    assert sess["data"].get("close_blocked") == {"id": "c9"}


@pytest.mark.asyncio
async def test_r9c_with_a_recorded_fill_is_still_an_error_not_a_booking():
    """R9c reorder guard: the entry DID record a fill, the ref is unreadable after the
    close, Alpaca liquidation fills exist: still error + alert (state unknown), never a
    _traded_flat booking at a guess."""
    clock = FakeClock(PLAN.close + timedelta(minutes=4))
    feed = FakeFeed(clock, day_bars())
    broker = _U(feed, lookup="error", listed=False)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=0)
    await _entering([{"id": None, "ref": "r1", "side": "entry"}],
                    entry_order={"status": "cancel_unconfirmed", "filled": 1,
                                 "fill_price": 0.30, "leg_prices": {}})
    r = make(clock, feed, broker, entry_price="natural")
    await r._after_close(r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "state unknown after the close" in sess["reason"]
    assert not sess["data"].get("broker_liquidation")


def test_rev9_mark_opening_matches_a_lost_reply_entry_by_its_client_order_id():
    """Nit: an entry whose id isn't known yet (lost reply) is matched by its tagged ref."""
    o = {"id": "x9", "client_order_id": ac.tag("r1"), "legs": [{"symbol": SHORT}]}
    assert mark_opening(o, (), {ac.tag("r1")})["opening"] is True
    assert mark_opening({"id": "c1", "legs": [{"symbol": SHORT}]}, (), {ac.tag("r1")})["opening"] is False


# --- CODE REVIEWER on #154-core (dd1e743): tests that pin the remaining mutants -------------
@pytest.mark.asyncio
async def test_rev10_n09_a_close_that_ended_unfilled_still_blocks_a_late_fold():
    """N09: a close was SENT and ended (rejected), so the day is back to 'open' with
    closes recorded; a late entry fill is alerted, never folded."""
    clock, feed, broker, r = _day({"sticky": True, "listed": False}, qty=2)
    broker.on_submit = lambda n: n == 1 and _fill(broker, broker.orders["o1"], 1)
    await run_until(r, clock, AT_1501, max_steps=4000)
    broker.reject_closes = "some rejection"
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=20), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"].get("closes")
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
    broker.sticky = False
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["entry_quantity"] == 1
    assert len([m for m in r.alerts if "after the close began" in m]) == 1


@pytest.mark.asyncio
async def test_rev10_n05_the_entry_recheck_runs_every_pass_after_the_final_close():
    """N05: from 15:50 the entry re-check runs on EVERY pass - also once the final close
    is done (here blocked by the entry order) - not only every U_RETRY."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=5), max_steps=8000)
    assert (await store.get_session(KEY, DAY))["data"]["final_close"]["done"]
    n0 = broker.cancels.count("o1")
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=4), max_steps=8000)
    # every pass waits reprice_seconds (15 s): about 16 re-checks in 4 min, not 8
    assert broker.cancels.count("o1") - n0 >= 12


@pytest.mark.asyncio
async def test_rev10_d07_pin_alerts_still_fire_while_an_entry_order_holds_the_close():
    """D07: while the close is blocked by an entry order, the pin checks still run."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=5), max_steps=8000)
    feed.spot_price = 649.5                                          # between the strikes
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=8000)
    pins = [m for m in r.alerts if "PIN RISK" in m]
    assert len(pins) == 2 and "15:55" in pins[0] and "15:59" in pins[1]


async def _settled_entry_block(clock, broker, r, *, keep):
    """An open day whose entry order o1 is already settled (gone from U) but still named
    by close_blocked; ``keep`` = which record still knows o1 is an entry order."""
    await run_until(r, clock, AT_1501, max_steps=4000)
    broker.sticky = False
    await r._reconcile_entry(await store.get_session(KEY, DAY), r.plan(DAY))
    sess = await store.get_session(KEY, DAY)
    d = sess["data"]
    assert not d.get("unsettled")
    if keep != "late_fills":
        d["entry_late_fills"], d["entry_used"] = [], {}
    if keep != "order_ids":
        d.setdefault("entry_order", {})["order_ids"] = []
    else:
        d.setdefault("entry_order", {})["order_ids"] = ["o1"]
    d["close_blocked"] = {"id": "o1"}
    await store.save(sess)


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", ["late_fills", "order_ids"])
async def test_rev10_d02_d17_d18_a_settled_entry_block_is_dropped_never_booked(keep):
    """D02-D04, D17, D18: close_blocked names an entry order the entry side already
    settled; whichever record identifies it (the late fills, or the entry record's
    order ids), the block is dropped and the close runs - o1 is never read as a close."""
    clock, feed, broker, r = _e12p()
    await _settled_entry_block(clock, broker, r, keep=keep)
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert "close_blocked" not in sess["data"]
    assert not [c for c in sess["data"].get("closes") or [] if "o1" in (c.get("order_ids") or [])]
    assert sess["status"] == "closed"
    assert [o["qty"] for o in broker.submits if not o["opening"]] == [1]


@pytest.mark.asyncio
async def test_rev10_d15_the_runner_shares_a_lost_reply_ref_as_a_client_order_id():
    """D15: an entry known only by ref (reply lost, lookup failing) - the runner hands
    its tagged client_order_id to the broker."""
    clock, feed, broker, r = _day({"lose": True, "landed": "partial", "lookup": "error",
                                   "listed": False, "intents": False}, qty=2)
    await run_until(r, clock, AT_1501, max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    assert broker.entry_coids == {ac.tag("r1")}


@pytest.mark.asyncio
async def test_rev10_d16_the_real_listing_marks_an_entry_by_client_order_id(monkeypatch):
    """D16: the real broker's listing uses the shared client_order_ids: an entry with no
    known id and no position_intent is still marked opening; a close is not."""
    from app.broker import ledger
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker

    async def listing():
        return ([{"id": "x9", "client_order_id": ac.tag("r1"), "legs": [{"symbol": SHORT}]},
                 {"id": "c1", "client_order_id": ac.tag("c-ref"), "legs": [{"symbol": SHORT}]}],
                {"x9", "c1"})
    monkeypatch.setattr(ledger, "app_open_orders", listing)
    b = AlpacaSpreadBroker("qqq_test")
    b.entry_coids = {ac.tag("r1")}
    out = await b.working_orders({SHORT, LONG})
    assert {o["id"]: o["opening"] for o in out} == {"x9": True, "c1": False}
