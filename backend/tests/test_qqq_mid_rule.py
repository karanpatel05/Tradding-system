"""The QQQ mid rule (user decision 2026-12-08, ADR-0010), for the entry and the close:
each try is priced at the CURRENT mid for 5 tries, then conceding 0.01, then holding at
0.02 (never more). Every try rests 1 s (cancel-confirm-resend when the price moves);
in the hold phase a replacement waits min_replace_seconds after the last one. The
close never goes above the spread width (the user's $1.00 cap)."""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests.test_qqq_fast_polling import START, _runner, _TimedBroker
from tests.test_qqq_spread_runner import LONG, SHORT

# 12-08's entry quotes: mid credit 1.83 - 1.475 = 0.355, natural 0.34.
ENTRY_Q = {SHORT: {"bid": 1.82, "ask": 1.84, "mid": 1.83},
           LONG: {"bid": 1.47, "ask": 1.48, "mid": 1.475}}


# --- pricing helpers -------------------------------------------------------------------
STEPS = QqqSpreadParams().mid_concessions


def test_concession_schedule_is_5_mids_then_001_then_002():
    assert STEPS == (0, 0, 0, 0, 0, 0.01, 0.02)           # user decision 2026-12-08
    assert [L.concession(k, STEPS) for k in range(9)] == [0] * 5 + [0.01, 0.02, 0.02, 0.02]


def test_entry_limit_rounds_toward_the_mid_and_never_concedes_more_than_002():
    mid = L.mid_credit(ENTRY_Q, SHORT, LONG)
    assert mid == pytest.approx(0.355)
    limits = [L.mid_entry_limit(mid, L.concession(k, STEPS), 0.02) for k in range(8)]
    assert limits == [0.36] * 5 + [0.35, 0.34, 0.34]
    assert all(mid - x <= 0.02 + 1e-9 for x in limits)
    assert L.mid_entry_limit(0.05, 0.10, 0.02) == 0.02          # never below min_credit


@pytest.mark.parametrize("mid, give, want", [
    (0.305, 0.0, 0.30), (0.305, 0.02, 0.32), (0.305, 0.10, 0.40),   # down, toward the mid
    (0.955, 0.10, 1.00),                                           # capped at the width
    (1.26, 0.0, 1.00),                                             # deep ITM: cap from try 1
    (0.0, 0.0, 0.01),                                              # never below a cent
])
def test_close_limit(mid, give, want):
    assert L.mid_close_limit(mid, give, 1.0) == want
    assert L.mid_close_limit(mid, give, 1.0) - mid <= give + 1e-9 or want in (0.01, 1.0)


def test_close_mid_needs_valid_quotes():
    ok = {SHORT: {"bid": 0.40, "ask": 0.44}, LONG: {"bid": 0.10, "ask": 0.12}}
    assert L.mid_debit(ok, SHORT, LONG) == pytest.approx(0.31)
    assert L.mid_debit({SHORT: ok[SHORT]}, SHORT, LONG) is None
    assert L.mid_debit({SHORT: {"bid": 0.5, "ask": 0.4}, LONG: ok[LONG]}, SHORT, LONG) is None
    # 12-01 shape: far OTM, the long has no bid. The mid is a cent; it can't fill
    # (nothing to sell the long into) and both legs expire worthless.
    far = {SHORT: {"bid": 0.0, "ask": 0.02}, LONG: {"bid": 0.0, "ask": 0.01}}
    assert L.mid_close_limit(L.mid_debit(far, SHORT, LONG), 0.10, 1.0) == 0.10


def test_params_validate_the_rule():
    assert QqqSpreadParams().validate() == []
    assert QqqSpreadParams(mid_concessions=(0.0, 0.2)).validate()        # above 0.10
    assert QqqSpreadParams(mid_concessions=(0.0, 0.10, 0.02)).validate() # must rise
    assert QqqSpreadParams(mid_concessions=()).validate()
    assert QqqSpreadParams(quick_seconds=0.1).validate()
    assert QqqSpreadParams(hold_seconds=0.1).validate()
    assert QqqSpreadParams(min_replace_seconds=-1).validate()


# --- the order loop ----------------------------------------------------------------------
def _mid_runner():
    """The defaults: 7 tries of 1 s, then 1 s hold windows (the polling tests pin
    quick_tries=0 and 15 s windows in their own _runner)."""
    return _runner(quick_tries=QqqSpreadParams().quick_tries, hold_seconds=1.0)

async def _work(r, broker, quotes, deadline_s, opening=True):
    r.broker = broker
    price = (r._entry_price if opening else
             lambda q, s, l, k: r._close_price(q, s, l, k, 1.0))

    async def reprice(attempt):
        return price(quotes, SHORT, LONG, attempt)
    return await r._work_order(SHORT, LONG, 54, price(quotes, SHORT, LONG, 0), opening,
                               START + timedelta(seconds=deadline_s), reprice,
                               cancel_at_deadline=True)


@pytest.mark.asyncio
async def test_five_mid_tries_then_001_then_hold_at_002():
    """Quotes unchanged: the mid order rests through tries 1-5 (same limit, no churn);
    try 6 at mid - 0.01 (5 s) and try 7 at mid - 0.02 (6 s), each after a confirmed
    cancel; the 0.02 bound then rests in 1 s windows until the deadline."""
    clock, r = _mid_runner()
    b = _TimedBroker(clock)
    work = await _work(r, b, ENTRY_Q, deadline_s=31)
    assert [(round((t - START).total_seconds(), 2), p) for t, p in b.submits] == [
        (0, 0.36), (5.0, 0.35), (6.0, 0.34)]
    assert b.cancels == [5.0, 6.0, 31.0]
    assert work["status"] == "unfilled_by_deadline"
    tries = work["tries"]
    assert [(t["attempt"], t["limit"], t["concession"], t["mid"]) for t in tries] == [
        (0, 0.36, 0, 0.355), (5, 0.35, 0.01, 0.355), (6, 0.34, 0.02, 0.355)]
    assert all(t["decided_at"] and t["submitted_at"] for t in tries)
    # One read per 1 s window after the first (fast reads only in window 1): the budget.
    assert len(b.reads) == 4 + 30


@pytest.mark.asyncio
async def test_a_moving_mid_is_followed_every_second():
    """Tries 1-5 follow the CURRENT mid, re-priced every 1 s via cancel-confirm."""
    clock, r = _mid_runner()
    b = _TimedBroker(clock)
    quotes = dict(ENTRY_Q)
    mids = iter([1.80, 1.79, 1.78])                       # the short leg's mid falls

    async def reprice(attempt):
        quotes[SHORT] = {**quotes[SHORT], "mid": next(mids, 1.78)}
        return r._entry_price(quotes, SHORT, LONG, attempt)
    r.broker = b
    await r._work_order(SHORT, LONG, 54, r._entry_price(ENTRY_Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=3), reprice, cancel_at_deadline=True)
    # mids 0.325, 0.315 (at the mid, rounded up): 0.33 at 1 s, 0.32 at 2 s
    assert [(round((t - START).total_seconds(), 2), p) for t, p in b.submits] == [
        (0, 0.36), (1.0, 0.33), (2.0, 0.32)]


@pytest.mark.asyncio
async def test_hold_phase_replaces_at_most_every_min_replace_seconds():
    """At the 0.02 bound a mid moving every second is followed, but an order is replaced
    at most once per min_replace_seconds (3 s): the Alpaca request budget."""
    clock, r = _mid_runner()
    b = _TimedBroker(clock)
    quotes = {k: dict(v) for k, v in ENTRY_Q.items()}
    r.broker = b

    async def reprice(attempt):
        if attempt > 7:                                   # the mid moves 1 cent a second
            quotes[SHORT]["mid"] = round(quotes[SHORT]["mid"] - 0.01, 4)
        return r._entry_price(quotes, SHORT, LONG, attempt)
    await r._work_order(SHORT, LONG, 54, r._entry_price(ENTRY_Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=16), reprice, cancel_at_deadline=True)
    at = [round((t - START).total_seconds(), 2) for t, _ in b.submits]
    assert at[:3] == [0, 5.0, 6.0]
    assert at[3:] == [9.0, 12.0, 15.0]                    # every 3 s, not every second


@pytest.mark.asyncio
async def test_a_miss_then_fill_at_the_first_concession():
    """The mid - 0.01 order (5 s) fills 0.5 s later: seen at the next 1 s read, 6 s in."""
    clock, r = _mid_runner()
    b = _TimedBroker(clock)                               # the mid order never fills
    real_submit = b.submit_spread

    async def submit(*a, **k):
        out = await real_submit(*a, **k)
        if len(b.submits) == 2:
            b.fill_after = 0.5
        return out
    b.submit_spread = submit
    work = await _work(r, b, ENTRY_Q, deadline_s=60)
    assert work["status"] == "filled" and [p for _, p in b.submits] == [0.36, 0.35]
    assert (clock.now() - START).total_seconds() == pytest.approx(6.0)


@pytest.mark.asyncio
async def test_deep_itm_close_rests_at_the_cap_without_churn():
    """Mid debit 1.26 > the $1.00 width: every try prices 1.00, so one order rests."""
    clock, r = _mid_runner()
    b = _TimedBroker(clock)
    itm = {SHORT: {"bid": 5.20, "ask": 5.40}, LONG: {"bid": 3.95, "ask": 4.13}}
    work = await _work(r, b, itm, deadline_s=20, opening=False)
    assert [p for _, p in b.submits] == [1.00] and b.cancels == [20.0]
    assert work["tries"][0]["mid"] == pytest.approx(1.26)


@pytest.mark.asyncio
async def test_a_missing_quote_keeps_the_resting_order():
    clock, r = _mid_runner()
    b = _TimedBroker(clock)
    r.broker = b

    async def reprice(attempt):
        return r._entry_price({}, SHORT, LONG, attempt)    # no quote: None
    await r._work_order(SHORT, LONG, 54, r._entry_price(ENTRY_Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=5), reprice, cancel_at_deadline=True)
    assert [p for _, p in b.submits] == [0.36] and b.cancels == [5.0]


# --- the 15:55 last resort (user decision 2026-12-08) ------------------------------------
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock,  # noqa: E402
                                          FakeFeed, alerts_with, closing_submits,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: E402,F401  (autouse: fresh rows)


class _TakeableBroker(FakeBroker):
    """Fills a close only at the takeable debit (short ask - long bid) or better, and
    never when the long has no bid (nothing to sell it into). ``hold`` keeps every
    close unfilled."""
    hold = False

    def _maybe_fill(self, o):
        if o["opening"] or o["status"] != "new":
            return super()._maybe_fill(o)
        q = self.feed.quotes
        sa, lb = q[o["s"]]["ask"], q[o["l"]]["bid"]
        if self.hold or lb <= 0 or o["price"] < round(sa - lb, 2) - 1e-9:
            return
        o.update(status="filled", filled_qty=str(o["qty"]), filled_avg_price=str(o["price"]),
                 legs=[{"symbol": o["s"], "filled_avg_price": str(sa)},
                       {"symbol": o["l"], "filled_avg_price": str(round(sa - o["price"], 4))}])
        self.net[o["s"]] += o["qty"]
        self.net[o["l"]] -= o["qty"]


# Half-spread 0.20 > 0.10: mid 0.40, takeable 0.60; mid + 0.10 = 0.50 never fills.
WIDE = {SHORT: {"bid": 0.50, "ask": 0.80, "mid": 0.65}, LONG: {"bid": 0.20, "ask": 0.30, "mid": 0.25}}
DEEP_ITM = {SHORT: {"bid": 5.20, "ask": 5.40, "mid": 5.30}, LONG: {"bid": 3.95, "ask": 4.13, "mid": 4.04}}
NO_LONG_BID = {SHORT: {"bid": 0.0, "ask": 0.02, "mid": 0.01}, LONG: {"bid": 0.0, "ask": 0.01, "mid": 0.005}}


async def _held_to_the_close(quotes, hold=False):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _TakeableBroker(feed)
    broker.hold = hold
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    feed.quotes = {k: dict(v) for k, v in quotes.items()}
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_last_resort_closes_at_the_takeable_price_at_1555():
    clock, feed, broker, r = await _held_to_the_close(WIDE)
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    prices = [c["price"] for c in closing_submits(broker)]
    assert prices[:3] == [0.40, 0.41, 0.42]                 # the mid rule from 15:50
    assert max(prices[:-1]) <= 0.42 and prices[-1] == 0.60  # then the takeable at 15:55
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == 0.60
    assert sess["data"]["last_resort"]["at"] >= PLAN.close_deadline.isoformat()
    last = sess["data"]["closes"][-1]["tries"][-1]
    assert (last["takeable"], last["limit"]) == (0.60, 0.60)


@pytest.mark.asyncio
async def test_last_resort_reprices_to_the_current_takeable():
    """Unfilled at 0.60, the takeable moves to 0.70: cancel-confirm, resend at 0.70."""
    clock, feed, broker, r = await _held_to_the_close(WIDE, hold=True)
    await run_until(r, clock, PLAN.close_deadline + timedelta(seconds=30), max_steps=800)
    assert closing_submits(broker)[-1]["price"] == 0.60
    feed.quotes[SHORT].update(ask=0.90)                     # takeable 0.70
    broker.hold = False
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    assert [c["price"] for c in closing_submits(broker)][-2:] == [0.60, 0.70]
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["exit_debit"] == 0.70


@pytest.mark.asyncio
async def test_deep_itm_keeps_resting_at_the_cap():
    """Takeable 1.27 > the $1.00 width: the resting 1.00 close is kept (no churn); it
    expires both ITM if it never fills, costing the same $1.00."""
    clock, feed, broker, r = await _held_to_the_close(DEEP_ITM)
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    prices = [c["price"] for c in closing_submits(broker)]
    assert prices == [1.00] and all(p <= 1.00 for p in prices)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["last_resort"]["kept_resting"] is True


@pytest.mark.asyncio
async def test_a_long_with_no_bid_still_cannot_fill_and_expires():
    clock, feed, broker, r = await _held_to_the_close(NO_LONG_BID)
    await run_until(r, clock, PLAN.close + timedelta(minutes=5), max_steps=900)
    prices = [c["price"] for c in closing_submits(broker)]
    assert prices[-1] == 0.02 and max(prices) <= 1.00       # the takeable = the short's ask
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "still open after the close" in sess["reason"]


@pytest.mark.asyncio
async def test_nothing_is_sent_when_alpaca_already_liquidated():
    clock, feed, broker, r = await _held_to_the_close(WIDE, hold=True)
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))   # 15:45
    broker.liquidate()
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    assert closing_submits(broker) == []
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and "last_resort" not in sess["data"]


@pytest.mark.asyncio
async def test_pin_alerts_still_fire_with_the_last_resort_working():
    clock, feed, broker, r = await _held_to_the_close(WIDE, hold=True)
    feed.spot_price = 649.40
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    pins = alerts_with(r, "PIN RISK")
    assert len(pins) == 2 and "15:55" in pins[0] and "15:59" in pins[1]
