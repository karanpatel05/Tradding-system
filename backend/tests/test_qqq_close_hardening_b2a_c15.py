"""PR B2a (docs/qqq-close-hardening-table.md, C15), hold_to_expiry OFF: before the first
close, a ledger above the booked position (an entry fill not folded yet - a failed re-check
read, or a fill racing the close's read) sends nothing until the fill is folded at its own
prices; then the close books exactly what it sent. From the 12-22 survey probes."""
from datetime import timedelta

import pytest

from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, run_until, store,
                                          trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401
from tests.test_qqq_recovery_table import _day, _e12p, _fill, _invariants  # noqa: F401

UNFILLABLE = {SHORT: {"bid": 1.55, "ask": 1.65, "mid": 1.60},
              LONG: {"bid": 0.28, "ask": 0.32, "mid": 0.30}}   # mid debit 1.30 > 1.00 cap


def _closes(broker):
    return [o for o in broker.submits if not o["opening"]]


def _dups(r):
    return {m for m in r.alerts if r.alerts.count(m) > 1}


@pytest.mark.asyncio
async def test_c15_unfolded_late_fill_close_books_what_it_sent():
    clock, feed, broker, r = _e12p()                       # qty 2, 1 filled, sticky cancel
    await run_until(r, clock, PLAN.final_close, max_steps=12000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == 1
    _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)   # the rest fills now
    broker.sticky = False
    broker.fail_leg_q = 1                     # the 15:50 entry re-check's ledger read fails
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=12000)
    sess = await store.get_session(KEY, DAY)
    tr = await trades()
    closes = _closes(broker)
    print("C15 observed:", [c["qty"] for c in closes], sess["status"],
          {k: sess["data"].get(k) for k in ("open_qty", "entry_quantity",
                                            "late_entry_alerted")},
          sess["realized_pnl"], [(t.side, t.quantity, t.status, t.exit_price) for t in tr],
          [m for m in r.alerts if "after the close began" in m], broker.net)
    assert closes and closes[0]["qty"] == 2
    assert sess["data"]["entry_quantity"] == 2          # folded first
    assert sess["status"] == "closed"
    assert all(t.status == "closed" for t in tr)
    assert sum(t.quantity for t in tr if t.side == "sell") == 2   # booked what was sent
    # 2 spreads: credits 0.30 + 0.40, debit = the close's fill
    debit = sess["data"]["exit_debit"]
    assert sess["realized_pnl"] == pytest.approx((0.30 + 0.40 - 2 * debit) * 100, abs=0.02)


# --- I7/E16 close half --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_c15b_entry_fill_races_the_close_ledger_read():
    """C15 via a race (no read failure): the rest of the entry fills between the 15:50
    entry re-check and _close's ledger read."""
    clock, feed, broker, r = _e12p()
    await run_until(r, clock, PLAN.final_close, max_steps=12000)
    orig = broker.working_orders
    state = {"done": False}

    async def racing(symbols):
        if not state["done"] and r.clock.now() >= PLAN.final_close:
            state["done"] = True
            broker.sticky = False
            _fill(broker, broker.orders["o1"], 2, short=0.60, long=0.20)
        return await orig(symbols)
    # the first listing at/after 15:50 is _settle_unsettled's; make the race the next one
    calls = {"n": 0}

    async def second(symbols):
        calls["n"] += 1
        if calls["n"] == 2:
            return await racing(symbols)
        return await orig(symbols)
    broker.working_orders = second
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=12000)
    sess = await store.get_session(KEY, DAY)
    tr = await trades()
    closes = _closes(broker)
    print("C15b observed:", [c["qty"] for c in closes], sess["status"],
          sess["data"].get("close_blocked"),
          {k: sess["data"].get(k) for k in ("open_qty", "entry_quantity")},
          sess["realized_pnl"], [(t.side, t.quantity, t.status) for t in tr], r.alerts)
    assert closes and closes[0]["qty"] == sess["data"]["entry_quantity"] == 2
    assert sum(t.quantity for t in tr if t.side == "sell" and t.status == "closed") == 2
