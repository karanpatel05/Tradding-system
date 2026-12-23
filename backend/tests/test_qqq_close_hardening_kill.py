"""PR B, K1 (docs/qqq-close-hardening-table.md): the QQQ session reconciled after the kill
switch's flatten - runner.after_kill_reconcile / QqqCreditSpreadStrategy.after_kill_reconcile,
called by BACKEND's kill path. It acts only on the day's own close orders (cancel if
working, book if filled) and returns what it can't resolve. Every day, hold on or off."""
from datetime import timedelta

import pytest

from tests.test_qqq_close_hardening_lost_reply import _C
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeClock, FakeFeed,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


async def _killed_at(when, *, hold=False, **kw):
    """A day run to ``when``, then the worker stops (the kill): a fresh runner reconciles."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _C(feed, **kw)
    r = make(clock, feed, broker, hold_to_expiry=hold)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    return clock, feed, broker, r


def _flatten(broker):
    broker.net = {SHORT: 0, LONG: 0}                     # the kill's market close filled


@pytest.mark.asyncio
async def test_k1_clean_after_a_flatten_returns_no_problem():
    clock, feed, broker, r = await _killed_at(None)
    await run_until(r, clock, PLAN.entry + timedelta(hours=2), max_steps=4000)
    _flatten(broker)
    assert await make(clock, feed, broker).after_kill_reconcile(DAY) == []


@pytest.mark.asyncio
async def test_k1_a_ledger_still_holding_before_the_bell_is_a_problem():
    """Every day (hold ON): the flatten didn't take the spread off - reported."""
    clock, feed, broker, r = await _killed_at(None, hold=True)
    await run_until(r, clock, PLAN.entry + timedelta(hours=2), max_steps=4000)
    out = await make(clock, feed, broker, hold_to_expiry=True).after_kill_reconcile(DAY)
    assert len(out) == 1 and "still holds short 1 / long 1" in out[0]


@pytest.mark.asyncio
async def test_k1_after_the_bell_a_held_spread_is_not_a_leftover():
    clock, feed, broker, r = await _killed_at(None, hold=True)
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    assert await make(clock, feed, broker, hold_to_expiry=True).after_kill_reconcile(DAY) == []


@pytest.mark.asyncio
async def test_k1_an_unknown_close_is_reported_and_a_found_one_cancelled():
    """Hold OFF: the 15:50 close's reply was lost (c1 rests, unlisted, lookup errors).
    After the kill: reported while unknown; once the lookup answers, c1 (ours) is
    cancel-confirmed - nothing of ours left working."""
    clock, feed, broker, r = await _killed_at(None, landed="resting", lookup="error",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    _flatten(broker)
    r2 = make(clock, feed, broker)
    out = await r2.after_kill_reconcile(DAY)
    assert len(out) == 1 and "ref c1" in out[0] and "unknown" in out[0]
    broker.lookup = "found"
    assert await r2.after_kill_reconcile(DAY) == []
    assert broker.orders[broker.lost]["status"] == "canceled"
    assert not (await store.get_session(KEY, DAY))["data"].get("close_unsettled")


@pytest.mark.asyncio
async def test_k1_a_close_that_filled_is_booked_at_its_own_fill():
    clock, feed, broker, r = await _killed_at(None, landed="filled", lookup="error",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    broker.lookup = "found"
    assert await make(clock, feed, broker).after_kill_reconcile(DAY) == []
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_k1_a_cancel_not_confirmed_is_reported():
    clock, feed, broker, r = await _killed_at(None, landed="resting", lookup="found",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=20), max_steps=400)
    _flatten(broker)

    async def sticky(oid, wait=6.0, step=0.25):
        return {**broker.orders[oid], "status": "pending_cancel"}
    broker.cancel_confirmed = sticky
    out = await make(clock, feed, broker).after_kill_reconcile(DAY)
    assert any("still working after the kill" in p for p in out), out


@pytest.mark.asyncio
async def test_k1_the_strategy_hook_reconciles_today(monkeypatch):
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    seen = {}

    class _R:
        async def after_kill_reconcile(self, day):
            seen["day"] = day
            return ["x"]
    st = QqqCreditSpreadStrategy.__new__(QqqCreditSpreadStrategy)
    monkeypatch.setattr(QqqCreditSpreadStrategy, "build_runner", lambda self: _R())
    import app.services.strategy_summary as ss
    monkeypatch.setattr(ss, "today_et", lambda: DAY)
    assert await st.after_kill_reconcile() == ["x"] and seen["day"] == DAY


# ARCHITECT's K1 contract: reconcile may read, DELETE the app's own tagged close orders in
# close_unsettled, book a fill and alert - never POST any order, never cancel anything
# else (an untagged order, an entry order).
async def _resting_close_and_others():
    clock, feed, broker, r = await _killed_at(None)
    feed.quotes[SHORT]["mid"] = 0.60                       # the 15:50 close rests
    await run_until(r, clock, PLAN.final_close + timedelta(seconds=20), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    ours = [m["id"] for m in sess["data"].get("close_unsettled") or []]
    assert len(ours) == 1 and broker.orders[ours[0]]["status"] == "new"
    # someone else's untagged order and an entry order, both working on the same legs
    broker.orders["x9"] = {"id": "x9", "status": "new", "qty": 1, "price": 0.5,
                           "opening": False, "s": SHORT, "l": LONG, "filled_qty": "0",
                           "client_order_id": "someone-else", "legs": []}
    broker.orders["e9"] = {"id": "e9", "status": "new", "qty": 1, "price": 0.2,
                           "opening": True, "s": SHORT, "l": LONG, "filled_qty": "0",
                           "legs": []}
    _flatten(broker)
    return clock, feed, broker, ours[0]


@pytest.mark.asyncio
async def test_k1_contract_a_leftover_tagged_close_one_delete_zero_posts():
    clock, feed, broker, ours = await _resting_close_and_others()
    cancels, submits = len(broker.cancels), len(broker.submits)
    out = await make(clock, feed, broker).after_kill_reconcile(DAY)
    assert out == []
    assert broker.cancels[cancels:] == [ours]                   # exactly one DELETE: ours
    assert len(broker.submits) == submits                       # zero POSTs
    assert broker.orders[ours]["status"] == "canceled"


@pytest.mark.asyncio
async def test_k1_contract_never_cancels_an_untagged_or_entry_order():
    clock, feed, broker, ours = await _resting_close_and_others()
    r2 = make(clock, feed, broker)
    for _ in range(2):                                          # the kill path's two passes
        await r2.after_kill_reconcile(DAY)
    assert "x9" not in broker.cancels and broker.orders["x9"]["status"] == "new"
    assert "e9" not in broker.cancels and broker.orders["e9"]["status"] == "new"


@pytest.mark.asyncio
async def test_k1_contract_an_unknown_close_is_never_cancelled_blind_or_resent():
    """A ref whose lookup errors: nothing to cancel by id, and nothing is POSTed."""
    clock, feed, broker, r = await _killed_at(None, landed="resting", lookup="error",
                                              listed=False)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=4000)
    broker.armed = True
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=4000)
    _flatten(broker)
    cancels, submits = len(broker.cancels), len(broker.submits)
    out = await make(clock, feed, broker).after_kill_reconcile(DAY)
    assert out and len(broker.cancels) == cancels and len(broker.submits) == submits
