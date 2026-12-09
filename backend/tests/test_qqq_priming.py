"""User-approved QQQ entry speed-ups (no rule change): both legs' quotes are read in
parallel, and at 10:29 the chain is loaded and the candidate strikes on both sides are
subscribed, so the 10:30 decision reads from the cache. Priming is best effort: a
failure, a missing spot or a timeout never blocks or skips the entry."""
import asyncio
import time
from datetime import date, timedelta

import pytest

from app.strategies.qqq_credit_spread import feed as F
from app.strategies.qqq_credit_spread import logic as L
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

EXP = date(2026, 12, 9)


class _Streamer:
    """A DXLink stand-in: the first quote of a symbol arrives ``delay`` s after its
    subscription; a subscribed symbol answers from the cache at once."""
    def __init__(self, delay=0.3, stale=()):
        self.delay, self.stale, self.subscribed = delay, set(stale), []
        self.cache: dict[str, tuple[dict, float]] = {}

    async def quote(self, sym, timeout=3.0):
        if sym not in self.subscribed:
            self.subscribed.append(sym)
            await asyncio.sleep(self.delay)
            age = 60 if sym in self.stale else 0
            self.cache[sym] = ({"bid": 1.00, "ask": 1.02}, time.time() - age)
        return self.cache[sym][0]

    def cached_quote(self, sym):
        return self.cache.get(sym, (None, None))


def _feed(streamer, strikes=range(640, 661)):
    f = F.TastytradeSpreadFeed()
    smap = {}
    for k in strikes:
        for right in ("P", "C"):
            occ = L.occ_symbol(EXP, right, float(k))
            smap[occ] = "." + occ
    f._streamer_syms = {EXP: smap}
    f._streamer = lambda: streamer
    return f


def _occ(right, k):
    return L.occ_symbol(EXP, right, float(k))


@pytest.mark.asyncio
async def test_both_legs_are_read_in_parallel():
    st = _Streamer(delay=0.3)
    f = _feed(st)
    t0 = time.monotonic()
    q = await f.option_quotes([_occ("P", 652), _occ("P", 651)], EXP)
    took = time.monotonic() - t0
    assert set(q) == {_occ("P", 652), _occ("P", 651)}
    assert took < 0.5                                     # one delay, not two (0.6 s)


@pytest.mark.asyncio
async def test_a_stale_cached_quote_waits_for_a_fresher_one_then_falls_back(monkeypatch):
    monkeypatch.setattr(F, "QUOTE_WAIT", 0.3)
    st = _Streamer(delay=0.0, stale={"." + _occ("P", 651)})
    f = _feed(st)
    q = await f.option_quotes([_occ("P", 652), _occ("P", 651)], EXP)
    assert set(q) == {_occ("P", 652)}                     # stale leg dropped, as before


@pytest.mark.asyncio
async def test_prime_subscribes_every_candidate_strike_on_both_sides():
    """Spot 652.40, reach 3: the hour could close 649.40-655.40. Puts sell
    floor(close) 649..655 and buy one below (648..654); calls sell ceil(close) 650..656
    and buy one above (651..657)."""
    st = _Streamer(delay=0.0)
    f = _feed(st)
    n = await f.prime(EXP, 652.40, reach=3.0)
    puts = {_occ("P", k) for k in range(648, 656)}
    calls = {_occ("C", k) for k in range(650, 658)}
    assert {s[1:] for s in st.subscribed} == puts | calls and n == len(puts | calls)
    # At 10:30 the chosen legs come straight from the cache: no new subscription.
    before = list(st.subscribed)
    q = await f.option_quotes([_occ("P", 652), _occ("P", 651)], EXP)
    assert len(q) == 2 and st.subscribed == before


@pytest.mark.asyncio
async def test_prime_without_a_chain_does_nothing():
    f = F.TastytradeSpreadFeed()

    async def empty(expiry):
        return {}
    f._symbol_map = empty
    assert await f.prime(EXP, 652.0) == 0


# --- the runner's 10:29 step -----------------------------------------------------------
class _PrimingFeed(FakeFeed):
    def __init__(self, clock, bars, behaviour="ok"):
        super().__init__(clock, bars)
        self.behaviour, self.primes = behaviour, []

    async def prime(self, expiry, spot):
        self.primes.append((self.clock.now(), expiry, spot))
        if self.behaviour == "raise":
            raise RuntimeError("chain down")
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        return 16


async def _run_from_1028(behaviour):
    clock = FakeClock(PLAN.entry - timedelta(minutes=2))
    feed = _PrimingFeed(clock, day_bars(), behaviour)
    r = make(clock, feed, FakeBroker(feed))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    return clock, feed, r


@pytest.mark.asyncio
async def test_primes_once_at_1029_then_enters_at_1030():
    clock, feed, r = await _run_from_1028("ok")
    assert len(feed.primes) == 1
    at, expiry, spot = feed.primes[0]
    assert at == PLAN.entry - timedelta(seconds=60) and expiry == DAY and spot == 652.0
    assert any("primed 16 option quotes" in m for m in r.journal)
    assert (await store.get_session(KEY, DAY))["status"] == "open"   # entered as usual


@pytest.mark.asyncio
@pytest.mark.parametrize("behaviour", ["raise", "hang"])
async def test_a_failed_or_hung_prime_never_blocks_or_skips_the_entry(behaviour, monkeypatch):
    if behaviour == "hang":
        # The FakeClock doesn't advance real time: bound the real wait for the test.
        from app.strategies.qqq_credit_spread import runner as R
        monkeypatch.setattr(R, "PRIME_LEAD", 2.1)
        monkeypatch.setattr(R, "PRIME_MARGIN", 2.0)
    clock, feed, r = await _run_from_1028(behaviour)
    assert len(feed.primes) == 1
    assert any("priming skipped" in m for m in r.journal)
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_a_feed_without_prime_is_fine():
    clock = FakeClock(PLAN.entry - timedelta(minutes=2))
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["status"] == "open"


@pytest.mark.asyncio
async def test_the_entry_is_tagged_with_its_decision_for_the_latency_recorder(monkeypatch):
    from app.broker import latency
    seen = []
    real = latency.decided

    def spy(action_id, at=None):
        seen.append((action_id, at))
        return real(action_id, at)
    monkeypatch.setattr(latency, "decided", spy)
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed))
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    from datetime import datetime
    assert seen and seen[0][0] == f"qqq_entry/{DAY.isoformat()}"
    assert seen[0][1] == datetime.fromisoformat(sess["data"]["decided_at"]).timestamp()
