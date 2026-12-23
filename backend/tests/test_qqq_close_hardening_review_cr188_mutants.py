"""PR B1 regression (CODE REVIEWER on #188): the surviving mutants pinned - M07 (a close's
same-ref resend refused with a 4xx resolves the lost ref, E8b), M13/M60 (a lost reply is
never a REJECTED or a "left working" alert), M11 (a re-price lost reply is unknown_state),
M33 (an unreadable close in U blocks a new close), M46 (after-close resolve books a fill)."""
from datetime import timedelta

import pytest

from tests.test_qqq_close_hardening_lost_reply import _C
from tests.test_qqq_close_hardening_review_sendpath import _day as sendpath_day
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeClock, FakeFeed, day_bars, make,
                                          run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401


class _C4xx(_C):
    """c1's reply is lost (it filled at Alpaca); the same-ref resend gets a plain 4xx."""

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if not opening and kw.get("ref") == "c1" and self.lost_done:
            self.resends.append(self.feed.clock.now())
            return {"transmitted": False, "http_status": 422, "ref": "c1",
                    "detail": "rejected by Alpaca: position intent mismatch, inferred: "
                              "buy_to_open, specified: buy_to_close"}
        return await super().submit_spread(s, l, qty, price, opening, **kw)


async def _open_day(broker_cls, **kw):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = broker_cls(feed, **kw)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_m07_close_resend_4xx_resolves_the_lost_ref_and_books_its_own_fill():
    """E8b for a close: the lost c1 filled; its same-ref resend is refused with a 4xx.
    The ref must be resolved (found -> booked at c1's own 0.30), never treated as a fresh
    rejection (counted, and 'intent mismatch' -> closed outside with no P&L)."""
    clock, feed, broker, r = await _open_day(_C4xx, landed="filled", lookup="found")
    broker.armed = True
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert broker.resends, "scenario: the same-ref resend must happen"
    assert r._close_rejects == 0, (r._close_rejects, r.alerts)
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert sess["data"]["exit_debit"] == pytest.approx(0.30)
    assert sess["realized_pnl"] == pytest.approx((0.25 - 0.30) * 100, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["missing", "error"])
async def test_m07_m13_lost_replacement_is_never_counted_as_a_reject(lookup):
    """C3 on the RE-PRICE path: a replacement whose reply was lost (then a same-ref 403,
    then the lookup says missing / errors) is not an Alpaca rejection: no reject count,
    no backoff, no REJECTED alert."""
    broker, r, sess = await sendpath_day(lookup)
    assert r._close_rejects == 0, (r._close_rejects, r.alerts)
    assert not any("REJECTED" in a or "rejected" in a for a in r.alerts), r.alerts


@pytest.mark.asyncio
async def test_m11_reprice_unknown_is_classified_unknown_state():
    broker, r, sess = await sendpath_day("error")
    statuses = [c.get("status") for c in sess["data"]["closes"]]
    assert "unknown_state" in statuses, statuses


class _Unreadable(_C):
    """A close x1 of this day rests at Alpaca, the listing lags on it and reading it by
    id fails (get_order -> None)."""

    async def get_order(self, oid):
        if oid == "x1":
            return None
        return await super().get_order(oid)

    async def working_orders(self, symbols):
        return [o for o in await super().working_orders(symbols) if o["id"] != "x1"]

    def _maybe_fill(self, o):
        if o["id"] == "x1":
            return
        super()._maybe_fill(o)


@pytest.mark.asyncio
async def test_m33_an_unreadable_close_in_u_blocks_a_new_close():
    """I1/I4: a close in close_unsettled whose read fails is 'unknown' - never treated as
    gone (a second close beside one that may fill)."""
    clock, feed, broker, r = await _open_day(_Unreadable)
    broker.orders["x1"] = {"id": "x1", "status": "new", "qty": 1, "price": 0.01,
                           "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0", "legs": []}
    sess = await store.get_session(KEY, DAY)
    sess["data"]["close_unsettled"] = [{"id": "x1", "ref": "zz", "side": "close",
                                        "state": "resting"}]
    await store.save(sess)
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=2), max_steps=4000)
    others = [o["id"] for o in broker.orders.values() if not o["opening"] and o["id"] != "x1"]
    assert others == [], others


@pytest.mark.asyncio
async def test_m46_after_close_resolves_a_close_that_filled():
    """The lost close c1 filled; its lookup errors until the bell, then recovers. The
    after-close pass resolves it and books c1's own fill (no 'still unresolved' alert)."""
    clock, feed, broker, r = await _open_day(_C, landed="filled", lookup="error")
    broker.armed = True
    await run_until(r, clock, PLAN.close, max_steps=4000)
    assert (await store.get_session(KEY, DAY))["data"].get("close_unsettled")
    broker.lookup = "found"
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", (sess["status"], sess["reason"], r.alerts)
    assert sess["data"]["exit_debit"] == pytest.approx(0.30)
    assert not any("still unresolved after the close" in a for a in r.alerts), r.alerts


@pytest.mark.asyncio
async def test_m60_a_close_that_never_landed_is_not_alerted_as_left_working():
    """The 15:50 close's reply is lost and the lookup says it never landed: the watcher
    re-sends it; no 'NOT flat ... left working' alert for an order that does not exist."""
    clock, feed, broker, r = await _open_day(_C, landed=None, lookup="missing")
    broker.armed = True
    await run_until(r, clock, PLAN.final_close + timedelta(minutes=1), max_steps=4000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["final_close"]["status"] == "not_landed", sess["data"]["final_close"]
    assert not any("left working" in a for a in r.alerts), r.alerts
