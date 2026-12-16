"""QQQ first-order price improvement (the user, 2026-12-15: "+1c for 3 s"): the FIRST
entry order goes at the natural plus improve_cents, capped at the highest cent strictly
below the mid, when that is above the natural; the first replace (the 3 s
min_replace_seconds guard) goes to the fresh natural, and every later try is the plain
natural rule. Only after any data/stub wait, off the clean read. improve_cents=0 is the
plain natural rule. Each day logs attempted, filled in the window and the fill vs the
natural."""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests.test_qqq_natural_entry import GOOD, LOW, _SeqFeed
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


def _first(nat, mid):
    return {"limit": nat, "natural": nat, "mid": mid, "decided_at": "x"}


@pytest.mark.parametrize("nat,mid,k,want", [
    (0.36, 0.375, 1, 0.37),      # 12-11: gap 1.5c -> natural + 1c
    (0.32, 0.335, 1, 0.33),      # 12-14
    (0.52, 0.545, 1, 0.53),      # 12-15: gap 2.5c, k=1 -> +1c only
    (0.52, 0.545, 2, 0.54),      # k=2 on a 2.5c gap -> +2c (still below the mid)
    (0.36, 0.37, 1, 0.36),       # gap 1.0c: natural + 1c would BE the mid -> none
    (0.36, 0.38, 2, 0.37),       # capped at the highest cent strictly below the mid
    (0.36, 0.375, 0, 0.36),      # 0 = off
])
def test_the_improved_first_price(nat, mid, k, want):
    clock = FakeClock(PLAN.entry)
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed), entry_price="natural", improve_cents=k)
    out = r._improve_first(_first(nat, mid))
    assert out["limit"] == want
    assert out.get("improvement", 0.0) == pytest.approx(round(want - nat, 2))


def test_the_mid_rollback_is_never_improved():
    clock = FakeClock(PLAN.entry)
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed), entry_price="mid", improve_cents=1)
    assert r._improve_first(_first(0.36, 0.375))["limit"] == 0.36


def test_the_setting_defaults_on_and_is_validated(monkeypatch):
    from app.config import get_settings
    assert QqqSpreadParams().improve_cents == 1 == get_settings().qqq_spread_improve_cents
    monkeypatch.setattr(get_settings(), "qqq_spread_improve_cents", 0)   # QQQ_SPREAD_IMPROVE_CENTS=0
    assert QqqSpreadParams.from_settings().improve_cents == 0
    assert QqqSpreadParams(improve_cents=3).validate()
    assert QqqSpreadParams(improve_cents=-1).validate()
    assert not QqqSpreadParams(improve_cents=0).validate()


async def _day(feed, clock, *, fill_open, k=1, until=None):
    broker = FakeBroker(feed, fill_open=fill_open)
    sent_at = []
    broker.on_submit = lambda n: sent_at.append(clock.now())
    r = make(clock, feed, broker, entry_price="natural", improve_cents=k)
    await run_until(r, clock, until or PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    opens = [(t, o["price"]) for t, o in zip(sent_at, broker.submits) if o["opening"]]
    return r, sess, opens


@pytest.mark.asyncio
async def test_first_order_at_natural_plus_1c_then_the_natural_at_the_3s_replace():
    """GOOD book: natural 0.22, mid 0.25. The first order sells at 0.23; nothing fills
    it here, so the first replace - 3 s later (min_replace_seconds) - is the natural."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    r, sess, opens = await _day(feed, clock, fill_open=False)
    assert [p for _, p in opens[:2]] == [0.23, 0.22]
    assert (opens[1][0] - opens[0][0]).total_seconds() == pytest.approx(3.0, abs=0.5)
    assert all(p == 0.22 for _, p in opens[1:])               # the natural from then on
    imp = sess["data"]["entry_improvement"]
    assert (imp["attempted"], imp["filled_in_window"], imp["limit"], imp["natural"]) == (
        True, False, 0.23, 0.22)
    # the fallback credit for an unpriced fill is the natural, never the improved price
    assert sess["data"]["limit_credit"] == 0.22
    assert any("not filled in the window" in m for m in r.journal)


@pytest.mark.asyncio
async def test_filled_in_the_window_logs_the_improvement_vs_the_natural():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    r, sess, opens = await _day(feed, clock, fill_open=True)
    assert [p for _, p in opens] == [0.23] and sess["status"] == "open"
    imp = sess["data"]["entry_improvement"]
    assert imp["attempted"] and imp["filled_in_window"]
    assert imp["first_order_age_s"] is not None and 0 <= imp["first_order_age_s"] <= 3.0
    assert imp["vs_natural"] == pytest.approx(imp["fill"] - 0.22)
    assert imp["vs_natural_dollars"] == pytest.approx(imp["vs_natural"] * 100 * 1)
    assert any("filled in the window" in m and "vs the natural" in m for m in r.journal)


@pytest.mark.asyncio
async def test_improvement_off_is_todays_natural_rule():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    r, sess, opens = await _day(feed, clock, fill_open=False, k=0)
    assert opens[0][1] == 0.22
    assert sess["data"]["entry_improvement"]["attempted"] is False
    assert not any("entry improvement" in m for m in r.journal)


@pytest.mark.asyncio
async def test_the_window_starts_only_after_a_wait_off_the_clean_read():
    """60 reads of a 0.01 credit (waiting), then GOOD: the improved first order is priced
    off the clean read, after the wait."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(60, LOW), (1, GOOD)])
    r, sess, opens = await _day(feed, clock, fill_open=False)
    assert opens[0][1] == 0.23
    assert opens[0][0] >= feed.reads[60]
    assert sess["data"]["entry_quote_wait"]["cleared"] is True


@pytest.mark.asyncio
async def test_a_fill_after_the_replace_is_not_in_the_window():
    """The 0.23 first order rests unfilled; the 3 s replace at the natural 0.22 fills:
    attempted, NOT filled in the window, and no improvement vs the natural."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = FakeBroker(feed, fill_open=False)
    sent = []

    def on_submit(n):
        sent.append(n)
        if n == 2:
            broker.fill_open = True                    # the replacement fills
    broker.on_submit = on_submit
    r = make(clock, feed, broker, entry_price="natural", improve_cents=1)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    imp = sess["data"]["entry_improvement"]
    assert [o["price"] for o in broker.submits if o["opening"]] == [0.23, 0.22]
    assert imp["attempted"] and not imp["filled_in_window"] and sess["status"] == "open"



# --- CODE REVIEWER S1/S2 (2026-12-15): the safety paths with the improvement ON ---------
class _RefuseFirstBroker(FakeBroker):
    """Alpaca refuses the first opening submit with a 429 (nothing lands)."""
    async def submit_spread(self, s, l, qty, price, opening, **kw):
        if opening and not getattr(self, "refused", None):
            self.refused = [round(price, 2)]
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        return await super().submit_spread(s, l, qty, price, opening)


@pytest.mark.asyncio
async def test_a_429_on_the_improved_first_submit_is_not_logged_as_attempted():
    """S1: the improved 0.23 is refused (never transmitted); _send re-prices to the fresh
    natural 0.22, which fills. The audit records the TRANSMITTED price: no attempt."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = _RefuseFirstBroker(feed)
    r = make(clock, feed, broker, entry_price="natural", improve_cents=1)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert broker.refused == [0.23]
    assert [o["price"] for o in broker.submits if o["opening"]] == [0.22]
    imp = sess["data"]["entry_improvement"]
    assert (imp["attempted"], imp["limit"], imp["filled_in_window"]) == (False, 0.22, False)
    assert sess["data"]["limit_credit"] == 0.22
    assert not any("entry improvement" in m for m in r.journal)


@pytest.mark.asyncio
async def test_a_stub_right_after_the_improved_first_order_is_held_then_the_natural():
    """S2: the book stubs right after the 0.23 order: it is never re-priced at the stub;
    once the book is real (natural 0.20) the next order is the natural. Not in window."""
    from tests.test_qqq_natural_entry import _mid_entry_stub_day
    r, broker, sess, entries = await _mid_entry_stub_day(20, PLAN.entry + timedelta(minutes=2),
                                                         improve_cents=1)
    assert entries[:2] == [0.23, 0.20] and 0.08 not in entries
    imp = sess["data"]["entry_improvement"]
    assert imp["attempted"] and not imp["filled_in_window"]
    assert sess["data"]["entry_stub_holds"]["count"] >= 15


@pytest.mark.asyncio
async def test_a_restart_while_entering_books_the_natural_never_the_improved_price():
    """S2 + nit: the worker dies with the improved 0.23 order out; the account shows it
    filled but no fill price is known. A fresh runner resolves the interrupted entry and
    books the conservative natural 0.22 (limit_credit), not the 0.23 limit."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in GOOD.items()}
    broker = FakeBroker(feed, fill_open=False)
    real = feed.option_quotes
    sent = []

    def on_submit(n):
        sent.append(n)
    broker.on_submit = on_submit

    async def dying(occs, expiry, max_age=30.0):
        if sent:                                    # the first reprice after the order
            raise RuntimeError("worker died")
        return await real(occs, expiry, max_age)
    feed.option_quotes = dying
    r1 = make(clock, feed, broker, entry_price="natural", improve_cents=1)
    with pytest.raises(RuntimeError):
        await run_until(r1, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "entering" and broker.submits[0]["price"] == 0.23
    feed.option_quotes = real
    broker.net.update({SHORT: -1, LONG: 1})          # filled at Alpaca, price unknown here
    r2 = make(clock, feed, broker, entry_price="natural", improve_cents=1)
    await run_until(r2, clock, clock.now() + timedelta(minutes=1), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open"
    assert sess["data"]["filled_credit"] == 0.22 and sess["data"]["filled_credit_source"] == "limit"
