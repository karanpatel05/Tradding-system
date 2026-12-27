"""QQQ on a 13:00 half day (the user, 12-24: trade every trading day, half days included).

Every action time comes from the session plan (XNYS close 13:00), never a 15:xx/16:xx
constant: entry 10:30, the entry order's deadline 12:50, hold to expiry with no close
order, the watch-only pass from 12:44, the classification at 13:04 from the 12:59 bar,
and the kill windows (flatten until 13:00, deferred 13:00-13:04 while the classification
is due, past the close from 13:04 until the next session's 09:30). The runner's own
half-day end to end (H15) is in test_qqq_hold_runner.py; this file pins the rest.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.broker import orders
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.runner import BAR_RETRY, WATCH_LEAD
from tests.test_kill_hold_to_expiry import _legs
from tests.test_qqq_awaiting_expiry import _at
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

ET = L.ET
HALF_DAYS = [date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)]


def _et(d: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm, ss), ET)


# --------------------------------------------------------------------- the plan's times
@pytest.mark.parametrize("d", HALF_DAYS)
def test_a_half_days_plan_derives_every_time_from_the_1300_close(d):
    plan = L.session_plan(d)
    assert plan.early_close and plan.close == _et(d, 13, 0)
    assert plan.entry == _et(d, 10, 30)
    assert plan.final_close == _et(d, 12, 50)
    assert plan.close_deadline == _et(d, 12, 55)
    assert plan.close - WATCH_LEAD == _et(d, 12, 44)                 # watch-only from
    assert plan.close + timedelta(minutes=4) == _et(d, 13, 4)        # the classification
    assert plan.close + timedelta(minutes=4) + BAR_RETRY == _et(d, 13, 10)
    assert plan.close - timedelta(minutes=1) == _et(d, 12, 59)       # its bar


@pytest.mark.parametrize("d", HALF_DAYS)
def test_the_entry_order_works_until_1250_not_1500(d):
    """entry_deadline 15:00 is capped at the final close: 12:50 on a half day."""
    from tests.test_qqq_spread_runner import FakeBroker, FakeClock, FakeFeed, make
    plan = L.session_plan(d)
    clock = FakeClock(plan.entry)
    feed = FakeFeed(clock, [])
    r = make(clock, feed, FakeBroker(feed))
    assert r.p.entry_deadline == "15:00"
    assert r._entry_deadline(plan) == _et(d, 12, 50)
    full = L.session_plan(date(2026, 11, 23))
    assert r._entry_deadline(full) == _et(full.day, 15, 0)      # a full day: unchanged


def test_the_kill_paths_calendar_agrees_with_the_runners_on_every_session():
    """The runner's times come from XNYS (logic.session_plan); the kill path's "past the
    close" from the ledger's own calendar (iron_fly.calendar). They must agree on every
    session, half days above all - else a half day's kill would flatten at 13:00-16:00
    (legs no longer tradable) or defer the wrong window."""
    import exchange_calendars as ec

    from app.broker.ledger import _close_on
    cal = ec.get_calendar("XNYS")
    days = cal.sessions_in_range("2026-01-01", cal.last_session)
    bad = [(str(s.date()), L.session_plan(s.date()).close.time(), _close_on(s.date()))
           for s in days if L.session_plan(s.date()).close.time() != _close_on(s.date())]
    assert not bad, bad[:5]
    assert {s.date() for s in days if L.session_plan(s.date()).early_close} >= set(HALF_DAYS)


# ------------------------------------------------------------------------ the kill windows
S, LG = "QQQ261224C00663000", "QQQ261224C00664000"       # 12-24-2026: closes 13:00


def _utc(hh, mm, ss=0, day=24):
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=timezone.utc)   # ET = UTC-5


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [_utc(17, 44), _utc(17, 59, 59)])      # 12:44, 12:59:59 ET
async def test_a_kill_before_the_1300_bell_flattens(broker, monkeypatch, now):  # noqa: F811
    """Before the bell the legs still trade: the kill sends their closes (the double
    refuses them, so flatten_all raises - what matters is that they were sent)."""
    _at(monkeypatch, now)
    _legs(broker, S, LG)
    with pytest.raises(RuntimeError):
        await orders.flatten_all()
    assert len(broker["writes"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("now, label", [
    (_utc(18, 0, 0), "CLASSIFYING"),          # 13:00:00
    (_utc(18, 3, 59), "CLASSIFYING"),         # 13:03:59
    (_utc(18, 4, 0), "PAST_CLOSE"),           # 13:04:00
    (_utc(21, 0, 0), "PAST_CLOSE"),           # 16:00 - long after a half day's close
    (_utc(14, 29, 59, day=28), "PAST_CLOSE"),  # Mon 12-28 09:29:59 (12-25 holiday, weekend)
])
async def test_a_kill_after_the_1300_bell_defers(broker, monkeypatch, now, label):  # noqa: F811
    _at(monkeypatch, now)
    _legs(broker, S, LG)
    msg = await orders.flatten_all()
    assert getattr(orders, label) in msg and broker["writes"] == []


@pytest.mark.asyncio
async def test_the_expiry_window_ends_at_the_next_sessions_0930(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, _utc(14, 30, 0, day=28))                         # Mon 12-28 09:30 ET
    _legs(broker, S, LG)
    with pytest.raises(RuntimeError, match="past the close, not booked"):
        await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_the_kill_classification_on_a_half_day_waits_to_1304():
    """KH2: a kill at 13:01 classifies at 13:04:05 (not 16:04); a kill at 12:59 leaves it
    to the worker (before the bell the kill flattens)."""
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    d = date(2026, 12, 24)
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=True))
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    async def classify(day=None):
        return "expiry_pending"
    strat.classify_held_day = classify
    assert await strat.classify_after_kill(_et(d, 12, 59), sleep=sleep, day=d) is None
    assert await strat.classify_after_kill(_et(d, 13, 1), sleep=sleep, day=d) == "expiry_pending"
    assert slept == [pytest.approx(3 * 60 + 5)]                      # to 13:04:05
    assert await strat.schedule_kill_classification(_et(d, 12, 59)) is None


@pytest.mark.parametrize("d", HALF_DAYS)
def test_the_half_days_expiry_window_is_its_own_close(d):
    """A held leg is past its close (nothing sent for it) from 13:00, not 16:00."""
    from app.broker.ledger import option_past_close
    occ = L.occ_symbol(d, "C", 663.0)
    assert not option_past_close(occ, _et(d, 12, 59, 59))
    assert option_past_close(occ, _et(d, 13, 0))


# ------------------------------------------------------------------------- end to end
@pytest.mark.asyncio
@pytest.mark.parametrize("d", [date(2026, 11, 27), date(2026, 12, 24)])
async def test_a_half_day_end_to_end_enters_at_1030_and_holds_to_1304(d):
    """Hold ON: the entry is sent at 10:30, no close order all day, the watch-only pass
    from 12:44, classified at 13:04 from the 12:59 bar - the worker done by 13:05."""
    from collections import defaultdict

    from app.strategies.qqq_credit_spread import store
    from tests.test_qqq_spread_runner import (KEY, FakeBroker, FakeClock, FakeFeed, make,
                                              run_until)
    plan = L.session_plan(d)
    clock = FakeClock(plan.open + timedelta(minutes=50))
    bars, px, t = [], 648.40, plan.open
    while t < plan.close:
        nxt = px + 2.2 / 59 if t < plan.entry else 652.0
        bars.append({"time": int(t.timestamp() * 1000), "open": px, "high": max(px, nxt) + .05,
                     "low": min(px, nxt) - .05, "close": nxt, "volume": 50_000.0})
        px, t = nxt, t + timedelta(minutes=1)

    class AnyFeed(FakeFeed):
        async def option_quotes(self, occs, expiry, max_age=30):
            q = [{"bid": .44, "ask": .48, "mid": .46}, {"bid": .20, "ask": .22, "mid": .21}]
            return {o: dict(q[i % 2]) for i, o in enumerate(occs)}
    feed = AnyFeed(clock, bars)

    class ByStrike(dict):
        def __missing__(self, occ):
            return ({"bid": .44, "ask": .48, "mid": .46} if "00650000" in occ
                    else {"bid": .20, "ask": .22, "mid": .21})
    feed.quotes = ByStrike()
    broker = FakeBroker(feed)
    broker.net = defaultdict(int)
    sent = []
    real = broker.submit_spread

    async def submit(s, l, qty, price, opening, **kw):
        sent.append((clock.now(), opening))
        return await real(s, l, qty, price, opening, **kw)
    broker.submit_spread = submit
    r = make(clock, feed, broker, hold_to_expiry=True)
    await run_until(r, clock, plan.entry + timedelta(minutes=11), max_steps=4000)
    opening = [t for t, o in sent if o]
    assert opening and _et(d, 10, 30) <= opening[0] < _et(d, 10, 31)
    assert (await store.get_session(KEY, d))["status"] == "open"
    await run_until(r, clock, plan.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, d)
    assert sess["status"] == "expiry_pending"
    held = sess["data"]["held_to_expiry"]
    assert held["price_source"] == "the 12:59 close"
    assert not [t for t, o in sent if not o]                          # no close order
