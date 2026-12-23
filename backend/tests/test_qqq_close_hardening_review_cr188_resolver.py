"""PR B1 regression (CODE REVIEWER on #188, resolver): a filled close stays in close_unsettled
until its booking is recorded - a ledger read error after the close, or a lagging ledger,
never drops it unbooked or ends the day "fill price unknown"; G1 for the new paths."""
from datetime import timedelta

import pytest

from tests.test_qqq_close_hardening_lost_reply import _C
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeClock, FakeFeed, day_bars, make,
                                          run_until, store, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class L(_C):
    ledger_fail = False

    async def leg_quantities(self, s, l):
        if self.ledger_fail:
            raise RuntimeError("ledger unreadable (one bad read)")
        return await super().leg_quantities(s, l)


@pytest.mark.asyncio
async def test_after_close_ledger_error_drops_a_filled_close_unbooked():
    """Hold OFF. The 15:50 close lands and fills but its reply is lost; the by-ref lookup
    errors until 16:03. At the 16:04 after-close pass the lookup answers (filled) but
    the app ledger read fails (leg_quantities raises)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = L(feed, landed="filled", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=3, seconds=50), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    print("16:03:50", sess["status"], sess["data"].get("close_unsettled"))
    assert sess["data"].get("close_unsettled")
    broker.lookup = "found"
    broker.ledger_fail = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=4, seconds=30), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    print("after:", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| close_unsettled", sess["data"].get("close_unsettled"),
          "| close_booked", sess["data"].get("close_booked"))
    print("alerts", *r.alerts, sep="\n  ")
    broker.ledger_fail = False
    await run_until(r, clock, PLAN.close + timedelta(minutes=30), max_steps=200)
    sess = await store.get_session(KEY, DAY)
    print("later:", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| close_unsettled", sess["data"].get("close_unsettled"))
    open_trades = [t for t in await trades() if getattr(t, "exit_time", None) is None]
    print("open leg records", len(open_trades))
    # Required: the filled close (broker.lost) is either booked at its own fill or kept
    # in close_unsettled for a retry - never dropped unbooked.
    assert (broker.lost in (sess["data"].get("close_booked") or [])
            or any(m.get("id") == broker.lost for m in sess["data"].get("close_unsettled") or [])), \
        (sess["status"], sess["reason"], sess["data"].get("close_unsettled"))


class Lag(_C):
    """leg_quantities answers with the pre-fill quantities on the Nth call after arming."""
    stale_at = None
    calls = 0

    async def leg_quantities(self, s, l):
        out = await super().leg_quantities(s, l)
        if self.stale_at is not None:
            self.calls += 1
            if self.calls == self.stale_at:
                return (1, 1)                       # one read lags the fill
        return out


@pytest.mark.asyncio
async def test_ledger_lag_during_resolver_settle_ends_unpriced_though_fill_known():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = Lag(feed, landed="filled", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=60), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closing" and sess["data"].get("close_unsettled")
    broker.lookup = "found"
    broker.stale_at = 2        # 1st: the watcher's drop check (fresh), 2nd: resolver settle
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    print("end:", sess["status"], "|", sess["reason"], "| pnl", sess["realized_pnl"],
          "| exit", sess["data"].get("exit_debit"), "| booked", sess["data"].get("close_booked"),
          "| closes", [(c.get("status"), c.get("order_ids"), c.get("fill_price"))
                       for c in sess["data"].get("closes") or []])
    print("alerts", *r.alerts, sep="\n  ")
    assert sess["status"] == "closed" and sess["data"].get("exit_debit") == pytest.approx(0.30), \
        (sess["status"], sess["reason"])


@pytest.mark.asyncio
async def test_g1_hold_on_new_paths_send_nothing():
    """A lost 15:50 close (hold OFF) left in close_unsettled; the day then runs with hold
    ON (resolver, after-close, K1): no close order is sent."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, landed="resting", lookup="error", listed=False)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=30), max_steps=8000)
    sends = (len(broker.close_sends), len(broker.resends))
    broker.lookup = "found"
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    await run_until(r2, clock, PLAN.close + timedelta(minutes=6), max_steps=400)
    out = await make(clock, feed, broker, hold_to_expiry=True).after_kill_reconcile(DAY)
    sess = await store.get_session(KEY, DAY)
    print("g1:", sends, (len(broker.close_sends), len(broker.resends)), out, sess["status"],
          sess["data"].get("close_unsettled"), broker.orders[broker.lost]["status"])
    assert (len(broker.close_sends), len(broker.resends)) == sends


@pytest.mark.asyncio
async def test_a_filled_close_the_ledger_hasnt_counted_yet_blocks_a_new_close():
    """A close in close_unsettled filled at Alpaca, but the ledger still shows the spread
    (it lags): never a second close beside it - that would over-close (I4)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    from tests.test_qqq_spread_runner import LONG, SHORT
    broker.orders["f1"] = {"id": "f1", "status": "filled", "qty": 1, "price": 0.3,
                           "opening": False, "s": SHORT, "l": LONG, "filled_qty": "1",
                           "filled_avg_price": "0.3",
                           "legs": [{"symbol": SHORT, "filled_avg_price": "0.4"},
                                    {"symbol": LONG, "filled_avg_price": "0.1"}]}
    sess = await store.get_session(KEY, DAY)
    sess["data"]["close_unsettled"] = [{"id": "f1", "ref": None, "side": "close",
                                        "state": "resting"}]
    await store.save(sess)                             # broker.net unchanged: the lag
    n = len(broker.submits)
    out = await r._close(PLAN, await store.get_session(KEY, DAY),
                         deadline=PLAN.close_deadline, cancel_at_deadline=False)
    assert out == "close_unknown" and len(broker.submits) == n
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["close_unsettled"][0]["state"] == "filled_unbooked"
