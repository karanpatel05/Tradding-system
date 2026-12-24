"""PR B2a, adversarial review round 1 (hold_to_expiry OFF, qty 1).

R1: after the 15:55 last resort's confirmed-unfilled cancel, no read stands between the
    cancel and the takeable send: the cancelled order leaves close_unsettled at once (no
    get_order on it again), and the listing read before the cancel is reused.
R2: a refusal the old-limit resend absorbed is never silent: a 422 counts toward
    CLOSE_MAX_REJECTS with its back-off (B1's rule; at the cap the day is abandoned and
    held, C7d), and no resting close is cancelled while capped or backing off - no
    unbounded cancel -> refused -> resend churn, before or after 15:55.
R3: a 429 the resend absorbed is never counted (C7c); it pauses re-pricing instead.
"""
from datetime import timedelta

import httpx
import pytest

from tests.test_qqq_close_hardening_b2a_c7 import _step_checked, fill_at, open_day
from tests.test_qqq_spread_runner import DAY, KEY, PLAN, SHORT, run_until, store
from tests.test_qqq_spread_runner import clean_db  # noqa: F401

REFUSED_422 = {"transmitted": False, "http_status": 422,
               "detail": "rejected by Alpaca: limit price out of range"}


def _cancels(broker) -> list:
    return [e for e in broker.events if e[0] == "cancel" and not e[2] and e[3] == "new"]


async def _to_last_resort(r, clock) -> None:
    await run_until(r, clock, PLAN.close_deadline - timedelta(seconds=1), max_steps=4000)


def _refuse_close_unless(broker, clock, keep: float, *, since=None, code=422):
    """Alpaca refuses every close send (from ``since``) priced other than ``keep``."""
    real = broker.submit_spread
    n = {"refused": 0, "kept": 0}

    async def submit(s, l, qty, price, opening, **kw):
        if not opening and (since is None or clock.now() >= since) \
                and round(price, 2) != round(keep, 2):
            n["refused"] += 1
            if code == 429:
                return {"transmitted": False, "http_status": 429,
                        "detail": "rate limited by Alpaca (429)"}
            return dict(REFUSED_422)
        if not opening:
            n["kept"] += 1
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    return n


def _fail_once_after_last_resort_cancel(broker, clock, what: str) -> dict:
    """The first read of ``what`` after the last resort's cancel fails."""
    real_cancel = broker.cancel_confirmed
    armed = {"on": True, "fired": False, "cancel_at": None}
    times = []
    real_submit = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        out = await real_submit(s, l, qty, price, opening, **kw)
        if not opening:
            times.append(("submit", clock.now()))
        return out
    broker.submit_spread = submit

    async def cancel(oid, wait=6.0, step=0.25):
        out = await real_cancel(oid, wait, step)
        if armed["on"] and not broker.orders[oid]["opening"] \
                and clock.now() >= PLAN.close_deadline:
            armed["on"], armed["cancel_at"] = False, clock.now()
            if what == "get_order":
                rg = broker.get_order

                async def get_order(o):
                    if o == oid and not armed["fired"]:
                        armed["fired"] = True
                        return None              # the real get_order on a 429 / timeout
                    return await rg(o)
                broker.get_order = get_order
            else:
                rw = broker.working_orders

                async def working_orders(syms):
                    if not armed["fired"]:
                        armed["fired"] = True
                        raise httpx.ReadTimeout("listing timed out")
                    return await rw(syms)
                broker.working_orders = working_orders
        return out
    broker.cancel_confirmed = cancel
    armed["times"] = times
    return armed


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["get_order", "working_orders"])
async def test_r1_no_read_between_the_last_resort_cancel_and_its_send(what):
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    armed = _fail_once_after_last_resort_cancel(broker, clock, what)
    viol = []
    while clock.now() < PLAN.close_deadline + timedelta(seconds=60):
        await _step_checked(r, broker, viol, what)
    assert armed["cancel_at"] is not None
    after = [t for k, t in armed["times"] if t >= armed["cancel_at"]]
    assert after and after[0] == armed["cancel_at"], (armed["cancel_at"], after[:2])
    assert not viol
    if what == "get_order":
        assert not armed["fired"]      # the cancelled order is never read again


@pytest.mark.asyncio
async def test_r2_refused_takeable_counts_backs_off_and_abandons():
    """From 15:55 Alpaca refuses (422) every takeable-price close, accepts the old limit.
    Each refusal is counted with its back-off; at the cap the day is abandoned (C7d),
    alerted once, and classified after the close - never a silent cancel/resend loop."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    old = float(broker.resting_closes()[0]["price"])
    n = _refuse_close_unless(broker, clock, old, since=PLAN.close_deadline)
    c0, j0 = len(_cancels(broker)), len(r.journal)
    viol = []
    while clock.now() < PLAN.close - timedelta(seconds=25):
        await _step_checked(r, broker, viol, "r2")
        assert len(broker.resting_closes()) <= 1, "two closes resting (I4)"
    assert not viol                                   # a close rests after every step
    assert n["refused"] == 4 and r._close_rejects == 4
    assert len(_cancels(broker)) - c0 == 4            # one cancel per counted refusal
    rejected = [m for m in r.journal[j0:] if m.startswith("QQQ close rejected (")]
    assert len(rejected) == 4 and "stays working" in rejected[0]
    assert [round(float(o["price"]), 2) for o in broker.resting_closes()] == [round(old, 2)]
    ab = [a for a in r.alerts if "ABANDONED" in a]
    kept = broker.resting_closes()[0]["id"]
    assert len(ab) == 1 and "after 4 rejections" in ab[0]
    # A close of ours still works: never "close by hand" alone (a hand close beside it
    # could close twice) - name it and say to cancel it first.
    assert f"cancel {kept} first" in ab[0] and "stays working until the bell" in ab[0]
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("close_abandoned")
    assert sess["status"] == "expiry_pending", (sess["status"], sess["reason"])
    assert len([a for a in r.alerts if "ABANDONED" in a]) == 1


@pytest.mark.asyncio
async def test_r2_refused_reprice_1550_1555_is_counted_not_churned():
    """15:50-15:55, the mid moves and Alpaca refuses every price but the first close's:
    the re-prices are counted and backed off (at most CLOSE_MAX_REJECTS cancels), the
    first close rests throughout."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    base = feed.option_quotes

    async def moving(occs, expiry, max_age=30):
        q = await base(occs, expiry, max_age)
        k = int((clock.now() - PLAN.final_close).total_seconds() // 4) % 5
        if SHORT in q and clock.now() >= PLAN.final_close:
            q[SHORT] = {"bid": .44 + .01 * k, "ask": .48 + .01 * k, "mid": .46 + .01 * k}
        return q
    feed.option_quotes = moving
    real = broker.submit_spread
    first = {"p": None}
    n = {"refused": 0}

    async def submit(s, l, qty, price, opening, **kw):
        if not opening:
            if first["p"] is None:
                first["p"] = round(price, 2)
            elif round(price, 2) != first["p"]:
                n["refused"] += 1
                return dict(REFUSED_422)
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    viol = []
    while clock.now() < PLAN.close_deadline - timedelta(seconds=1):
        await _step_checked(r, broker, viol, "r2b")
    assert not viol
    assert 1 <= n["refused"] <= 4 and r._close_rejects == n["refused"]
    assert len(_cancels(broker)) == n["refused"]
    assert len(broker.resting_closes()) == 1


@pytest.mark.asyncio
async def test_r2_refused_reprice_same_limit_is_not_retried_in_a_loop():
    """The rule's limit moves once and stays; every price but 0.25 is refused: counted,
    never ~100 silent cycles (review probe k7q: 97)."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    base = feed.option_quotes

    async def moved(occs, expiry, max_age=30):
        q = await base(occs, expiry, max_age)
        if SHORT in q and clock.now() >= PLAN.final_close + timedelta(seconds=10):
            q[SHORT] = {"bid": .47, "ask": .51, "mid": .49}
        return q
    feed.option_quotes = moved
    n = _refuse_close_unless(broker, clock, 0.25)
    while clock.now() < PLAN.close_deadline - timedelta(seconds=1):
        await r.step()
    assert 1 <= n["refused"] <= 4 and r._close_rejects == n["refused"]


@pytest.mark.asyncio
async def test_r3_absorbed_429_is_never_counted_and_paces_repricing():
    """From 15:55 every takeable-price close gets a 429, the old limit lands: never
    counted (C7c), no ABANDONED, a close always rests, and re-pricing waits
    CLOSE_REJECT_BACKOFF[0] between tries (no cancel every quick window)."""
    from app.strategies.qqq_credit_spread.runner import CLOSE_REJECT_BACKOFF
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    old = float(broker.resting_closes()[0]["price"])
    n = _refuse_close_unless(broker, clock, old, since=PLAN.close_deadline, code=429)
    c0 = len(_cancels(broker))
    viol = []
    end = PLAN.close - timedelta(seconds=25)
    while clock.now() < end:
        await _step_checked(r, broker, viol, "r3")
    assert not viol
    span = (end - PLAN.close_deadline).total_seconds()
    tries = len(_cancels(broker)) - c0
    assert n["refused"] >= 2 and r._close_rejects == 0
    assert tries <= span / CLOSE_REJECT_BACKOFF[0] + 1, tries
    assert not [a for a in r.alerts if "ABANDONED" in a]
    assert any("rate-limited by Alpaca (429)" in m for m in r.journal)


@pytest.mark.asyncio
async def test_r2_abandoned_then_the_resting_close_fills_books_it_closed():
    """Abandoned at the cap with the old-limit close still working; it fills at 15:58:
    the day is booked closed at THAT order's own prices - never classified as held to
    expiry (the after-close hold branch keys on close_abandoned, only while holding)."""
    clock, feed, broker, r = await open_day(hold_closes=True)
    await _to_last_resort(r, clock)
    old = float(broker.resting_closes()[0]["price"])
    _refuse_close_unless(broker, clock, old, since=PLAN.close_deadline)
    t_fill = PLAN.close_deadline + timedelta(minutes=3)
    while clock.now() < t_fill:
        await r.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["data"].get("close_abandoned") and sess["status"] in ("open", "closing")
    [o] = broker.resting_closes()
    fill_at(broker, o)                           # 0.30 / 0.10: a 0.20 debit, not the limit
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=20000)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed", (sess["status"], sess["reason"])
    assert broker.held() == 0
    # 0.25 credit - 0.20 debit = 0.05 x 100, less fees: booked at the fill, not 0.25
    assert sess["realized_pnl"] == pytest.approx(5.0, abs=1.0)
    assert not sess["data"].get("after_close_alerted")
