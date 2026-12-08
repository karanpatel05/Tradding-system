"""The QQQ mid rule (user decision 2026-12-08, ADR-0010), for the entry and the close:
each try is priced at the CURRENT mid, conceding 0, 0.05, then at most 0.10. The first
3 tries rest 1 s each (cancel-confirm-resend on a miss); later tries every 15 s. The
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
def test_concession_steps_to_the_cap():
    assert [L.concession(k, 0.05, 0.10) for k in range(5)] == [0, 0.05, 0.10, 0.10, 0.10]


def test_entry_limit_rounds_toward_the_mid_and_never_concedes_more_than_010():
    mid = L.mid_credit(ENTRY_Q, SHORT, LONG)
    assert mid == pytest.approx(0.355)
    limits = [L.mid_entry_limit(mid, L.concession(k, 0.05, 0.10), 0.02) for k in range(4)]
    assert limits == [0.36, 0.31, 0.26, 0.26]
    assert all(mid - x <= 0.10 + 1e-9 for x in limits)
    assert L.mid_entry_limit(0.05, 0.10, 0.02) == 0.02          # never below min_credit


@pytest.mark.parametrize("mid, give, want", [
    (0.305, 0.0, 0.30), (0.305, 0.05, 0.35), (0.305, 0.10, 0.40),   # down, toward the mid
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
    assert QqqSpreadParams(mid_step=0.2, mid_max_concession=0.1).validate()
    assert QqqSpreadParams(quick_seconds=0.1).validate()


# --- the order loop ----------------------------------------------------------------------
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
async def test_three_quick_tries_then_15s_at_the_bound():
    """Unfilled: 0.36, 0.31, 0.26 one second apart, each after a confirmed cancel; then
    the bound (0.26) rests - same price, so no replacement - until the deadline."""
    clock, r = _runner(quick_tries=3)
    b = _TimedBroker(clock)
    work = await _work(r, b, ENTRY_Q, deadline_s=31)
    assert [(round((t - START).total_seconds(), 2), p) for t, p in b.submits] == [
        (0, 0.36), (1.0, 0.31), (2.0, 0.26)]
    assert b.cancels == [1.0, 2.0, 31.0]
    assert work["status"] == "unfilled_by_deadline"
    tries = work["tries"]
    assert [(t["attempt"], t["limit"], t["concession"], t["mid"]) for t in tries] == [
        (0, 0.36, 0, 0.355), (1, 0.31, 0.05, 0.355), (2, 0.26, 0.10, 0.355)]
    assert all(t["decided_at"] and t["submitted_at"] for t in tries)


@pytest.mark.asyncio
async def test_a_quick_miss_then_fill_at_the_second_try():
    """The order fills 0.5 s into try 2: seen at the 0.75 s read, about 1.75 s in."""
    clock, r = _runner(quick_tries=3)
    b = _TimedBroker(clock)                               # try 1 never fills
    real_submit = b.submit_spread

    async def submit(*a, **k):
        out = await real_submit(*a, **k)
        if len(b.submits) == 2:
            b.fill_after = 0.5
        return out
    b.submit_spread = submit
    work = await _work(r, b, ENTRY_Q, deadline_s=60)
    assert work["status"] == "filled" and [p for _, p in b.submits] == [0.36, 0.31]
    assert (clock.now() - START).total_seconds() == pytest.approx(1.75)


@pytest.mark.asyncio
async def test_the_mid_is_followed_at_every_try():
    """A fresh quote each try: the limit follows the new mid less the try's concession."""
    clock, r = _runner(quick_tries=3)
    b = _TimedBroker(clock)
    quotes = dict(ENTRY_Q)
    mids = iter([1.80, 1.79, 1.78])                       # the short leg's mid falls

    async def reprice(attempt):
        quotes[SHORT] = {**quotes[SHORT], "mid": next(mids, 1.78)}
        return r._entry_price(quotes, SHORT, LONG, attempt)
    r.broker = b
    await r._work_order(SHORT, LONG, 54, r._entry_price(ENTRY_Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=3), reprice, cancel_at_deadline=True)
    # mids 0.325, 0.315: 0.325 - 0.05 -> 0.28; 0.315 - 0.10 -> 0.22 (up to the cent)
    assert [p for _, p in b.submits] == [0.36, 0.28, 0.22]


@pytest.mark.asyncio
async def test_deep_itm_close_rests_at_the_cap_without_churn():
    """Mid debit 1.26 > the $1.00 width: every try prices 1.00, so one order rests."""
    clock, r = _runner(quick_tries=3)
    b = _TimedBroker(clock)
    itm = {SHORT: {"bid": 5.20, "ask": 5.40}, LONG: {"bid": 3.95, "ask": 4.13}}
    work = await _work(r, b, itm, deadline_s=20, opening=False)
    assert [p for _, p in b.submits] == [1.00] and b.cancels == [20.0]
    assert work["tries"][0]["mid"] == pytest.approx(1.26)


@pytest.mark.asyncio
async def test_a_missing_quote_keeps_the_resting_order():
    clock, r = _runner(quick_tries=3)
    b = _TimedBroker(clock)
    r.broker = b

    async def reprice(attempt):
        return r._entry_price({}, SHORT, LONG, attempt)    # no quote: None
    await r._work_order(SHORT, LONG, 54, r._entry_price(ENTRY_Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=5), reprice, cancel_at_deadline=True)
    assert [p for _, p in b.submits] == [0.36] and b.cancels == [5.0]
