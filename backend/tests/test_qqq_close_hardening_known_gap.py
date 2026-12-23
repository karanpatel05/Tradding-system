"""PR B1's KNOWN GAP, pinned (CODE REVIEWER's round-5 probes q1-q3; the user, 12-23: "merge
now, fix later"). Multi-contract partial closes with hold_to_expiry OFF: per-fill prices are
rebuilt from Alpaca's cumulative averages, which these shapes get wrong. Each is a STRICT
xfail: the follow-up that books closes from Alpaca's per-fill FILL activities turns them
green (and must then drop the marker). See docs/qqq-close-hardening-table.md "Known gaps"."""
from datetime import timedelta
import pytest
from app.strategies.qqq_credit_spread import store
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, trades, make, run_until, FakeBroker,
                                          FakeClock, FakeFeed, day_bars, SHORT, LONG)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401
from tests.test_qqq_close_hardening_review_cr188_r3 import _fill
from tests.test_qqq_close_hardening_review_cr188_r4 import legs, _dump, PB

GAP = "known gap (docs/qqq-close-hardening-table.md): "


async def _n_open(n):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=n)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["open_qty"] == n
    s, l = sess["data"]["signal"]["short_symbol"], sess["data"]["signal"]["long_symbol"]
    return clock, feed, broker, r, sess, s, l


def _exits(tr):
    return {t[0]: t[3] for t in tr}


@pytest.mark.xfail(strict=True, reason=GAP + "(b) a split fill across a re-priced pair is "
                   "priced at the later order's cumulative average")
@pytest.mark.asyncio
async def test_q1_multi_order_A_then_W_part_booked_then_rest():
    """3 open. A (qty 3) cancelled with 1 @ 0.20 (short .30/long .10); W (qty 2) fills 1 @
    0.30 (short .40) and is left working; 15:55 settle books A:1 + W:1. W fills its 2nd @
    0.50 (short .60): W shows filled 2 avg 0.40, short avg 0.50. Truth: short exit
    (0.30+0.40+0.60)/3 = 0.4333; total exit debit 0.20+0.30+0.50 = 1.00."""
    clock, feed, broker, r, sess, s, l = await _n_open(3)
    broker.orders["A"] = {"id": "A", "status": "canceled", "qty": 3, "price": 0.2,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.2", "legs": legs(s, l, 0.3, 0.1)}
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 2, "price": 0.5,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 2)
    work = {"stage": "final", "status": "working_at_deadline", "working_order_id": "W",
            "order_ids": ["A", "W"], "filled": 2, "fill_price": 0.25,
            "leg_prices": {s: 0.35, l: 0.1}, "last_limit": 0.5,
            "filled_by": {"A": 1, "W": 1},
            "filled_px": {"A": {"net": 0.2, "legs": {s: 0.3, l: 0.1}},
                          "W": {"net": 0.3, "legs": {s: 0.4, l: 0.1}}}}
    sess["status"] = "closing"
    sess["data"]["closes"] = [work]
    sess["data"]["last_resort"] = {"at": "x", "kept_resting": True}
    await store.save(sess)
    clock.t = PLAN.close_deadline
    await r._settle_close(sess, work, "final")
    mid, _ = await _dump("after A+W1")
    broker.orders["W"].update(status="filled", filled_qty="2", filled_avg_price="0.4",
                              legs=legs(s, l, 0.5, 0.1))
    _fill(broker, s, l, 1)
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    end, tr = await _dump("after W2")
    print("booked_px", end["data"].get("close_booked_px"))
    assert end["status"] == "closed"
    # entry credit .25 x3 = 75; exit 1.00 -> pnl -25 (before fees)
    assert _exits(tr)["sell"] == pytest.approx(0.4333, abs=1e-3), tr


@pytest.mark.xfail(strict=True, reason=GAP + "(c) a ledger lagging filled_qty leaves the "
                   "last contract of a 3-lot close at the cumulative average")
@pytest.mark.asyncio
async def test_q2_ledger_lag_two_more_fills_one_drop():
    """3 open, single W (qty 3). Fill 1 @ 0.30 booked. Fills 2 (0.50) and 3 (0.70) arrive
    but the ledger shows only one more drop; then the last drop. Truth exit 1.50."""
    clock, feed, broker, r, sess, s, l = await _n_open(3)
    broker.orders["W"] = {"id": "W", "status": "partially_filled", "qty": 3, "price": 0.7,
                          "opening": False, "s": s, "l": l, "filled_qty": "1",
                          "filled_avg_price": "0.3", "legs": legs(s, l, 0.4, 0.1)}
    _fill(broker, s, l, 1)
    sess["status"] = "closing"
    sess["data"]["closes"] = [{"stage": "final", "status": "working_at_deadline",
                               "working_order_id": "W", "order_ids": ["W"], "filled": 0,
                               "fill_price": None, "leg_prices": {}, "last_limit": 0.7}]
    sess["data"]["last_resort"] = {"at": "x", "kept_resting": True}
    await store.save(sess)
    clock.t = PLAN.close_deadline + timedelta(seconds=30)
    await r._watch_once(PLAN, sess, clock.now())
    await _dump("after 1st")
    # fills 2 and 3: cumulative avg (0.3+0.5+0.7)/3 = 0.5, short (0.4+0.6+0.8)/3 = 0.6
    broker.orders["W"].update(status="filled", filled_qty="3", filled_avg_price="0.5",
                              legs=legs(s, l, 0.6, 0.1))
    _fill(broker, s, l, 1)                      # ledger shows only one more
    clock.t += timedelta(seconds=5)
    await r._watch_once(PLAN, sess, clock.now())
    await _dump("after lagged 2nd")
    _fill(broker, s, l, 1)
    for _ in range(3):
        clock.t += timedelta(seconds=5)
        await r._watch_once(PLAN, sess, clock.now())
    end, tr = await _dump("after 3rd")
    assert end["status"] == "closed"
    assert _exits(tr)["sell"] == pytest.approx(0.60, abs=1e-3), tr


class RaceB(PB):
    """W's 1st fill lands between _work_order's last poll (at 15:55) and the settle's
    ledger read."""
    raced = False

    async def leg_quantities(self, s, l):
        if (self.hold and not self.raced and self.W
                and self.orders[self.W]["status"] == "new"
                and self.feed.clock.now() >= PLAN.close_deadline):
            self.raced = True
            self.part()
        return await super().leg_quantities(s, l)


@pytest.mark.xfail(strict=True, reason=GAP + "(a) a fill between _work_order's last poll and "
                   "the 15:55 settle's ledger read is booked at last_limit and can leave the "
                   "rest filled_unbooked, held into expiry")
@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_q3_fill_between_last_poll_and_ledger_read(restart):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = RaceB(feed)
    r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=1), max_steps=4000)
    mid, _ = await _dump("15:55:01")
    print("raced", broker.raced, "closes", [(c.get("status"), c.get("order_ids"), c.get("filled_by"), c.get("fill_price"), c.get("last_limit")) for c in mid["data"].get("closes") or []])
    if restart:
        r = make(clock, feed, broker, max_contracts=2)
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=8000)
    end, tr = await _dump("END")
    print("U", end["data"].get("close_unsettled"))
    print("orders", {k: (v["status"], v["qty"], v["filled_qty"], v["price"]) for k, v in broker.orders.items() if not v["opening"]})
    print("net", broker.net)
    print("alerts", *r.alerts, sep="\n  ")
    assert broker.raced
    assert broker.net[SHORT] == 0 and broker.net[LONG] == 0, broker.net
    assert end["status"] == "closed", (end["status"], end["reason"])
    # W's contract was bought back at short 0.40: its record must say so (not the limit)
    assert end["data"]["close_booked"].get(broker.W) == 1, end["data"]["close_booked"]


@pytest.mark.xfail(strict=True, reason=GAP + "(a), 1 contract: no stuck day, but a fill in that "
                   "gap is booked at the limit price, not the fill")
@pytest.mark.asyncio
async def test_q3_one_contract_a_fill_in_that_gap_is_booked_at_its_fill():
    """q3 with qty 1: the day closes (no filled_unbooked, nothing held into expiry), but the
    contract's exit is booked at last_limit, not its own fill (0.30 = short 0.40 - long 0.10)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = RaceB(feed)
    r = make(clock, feed, broker, max_contracts=1)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=8000)
    end, tr = await _dump("END-1")
    assert broker.raced
    assert end["status"] == "closed", (end["status"], end["reason"])    # no stuck day
    assert end["data"]["exit_debit"] == pytest.approx(0.30), end["data"].get("exit_debit")
