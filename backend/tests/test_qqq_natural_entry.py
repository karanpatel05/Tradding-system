"""QQQ entry at the natural (user decisions 2026-12-10 and 2026-12-15, amending ADR-0010's
final rule): every try is priced at the fresh natural credit (short bid - long ask), never
below min_credit - NO floor at the 10:30 signal's natural ("i don't want to skip any
day"; fills below it are accepted) - re-read every 1 s and replaced at most every 3 s, at
the sized quantity until filled or 15:00. A try whose book looks stubbed (natural more
than stub_gap below the mid) keeps the resting order and re-reads; it never skips. Each
try logs the legs' displayed top-of-book sizes (log only). The close keeps the mid rule."""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests.test_qqq_fast_polling import START, _runner, _TimedBroker
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, closing_submits, day_bars, make, run_until,
                                          store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

# 12-08's entry quotes, with sizes: natural 1.82 - 1.48 = 0.34, mid 0.355.
Q = {SHORT: {"bid": 1.82, "ask": 1.84, "mid": 1.83, "bid_size": 40, "ask_size": 25},
     LONG: {"bid": 1.47, "ask": 1.48, "mid": 1.475, "bid_size": 60, "ask_size": 12}}


def test_natural_credit_and_its_limit():
    assert L.natural_credit(Q, SHORT, LONG) == pytest.approx(0.34)
    assert L.natural_entry_limit(0.34, 0.02) == 0.34
    assert L.natural_entry_limit(0.3449999, 0.02) == 0.34          # down to the cent
    assert L.natural_entry_limit(0.005, 0.02) == 0.02              # never below min_credit
    assert L.natural_entry_limit(-0.10, 0.02) == 0.02
    assert L.natural_credit({SHORT: {"ask": 1.84}, LONG: Q[LONG]}, SHORT, LONG) is None


def test_the_default_entry_price_is_the_natural():
    assert QqqSpreadParams().entry_price == "natural"
    assert QqqSpreadParams(entry_price="market").validate()


def _nat_runner(**kw):
    return _runner(entry_price="natural", quick_tries=0, hold_seconds=1.0, **kw)


def test_each_try_is_priced_at_the_natural_and_logs_the_book():
    clock, r = _nat_runner()
    p = r._entry_price(Q, SHORT, LONG, 0)
    assert (p["limit"], p["natural"], p["mid"], p["concession"]) == (0.34, 0.34, 0.355, None)
    assert p["legs"] == [
        {"symbol": SHORT, "side": "sell", "bid": 1.82, "ask": 1.84, "bid_size": 40, "ask_size": 25},
        {"symbol": LONG, "side": "buy", "bid": 1.47, "ask": 1.48, "bid_size": 60, "ask_size": 12}]


async def _moving(r, step, seconds=10):
    """The short's bid moves ``step`` a second from the signal's natural 0.34."""
    b = _TimedBroker(r.clock)
    quotes = {k: dict(v) for k, v in Q.items()}
    r.broker = b

    async def reprice(attempt):
        quotes[SHORT]["bid"] = round(quotes[SHORT]["bid"] + step, 2)
        return r._entry_price(quotes, SHORT, LONG, attempt)
    work = await r._work_order(SHORT, LONG, 54, r._entry_price(Q, SHORT, LONG, 0),
                               True, START + timedelta(seconds=seconds), reprice,
                               cancel_at_deadline=True)
    return b, work


@pytest.mark.asyncio
async def test_a_rising_natural_is_followed_at_most_every_3s_and_tries_carry_sizes():
    clock, r = _nat_runner()
    b, work = await _moving(r, +0.01)
    assert [round((t - START).total_seconds(), 2) for t, _ in b.submits] == [0, 3.0, 6.0, 9.0]
    assert [p for _, p in b.submits] == [0.34, 0.37, 0.40, 0.43]   # the fresh natural each time
    assert all(t["legs"][0]["bid_size"] == 40 and t["natural"] == t["limit"] for t in work["tries"])


@pytest.mark.asyncio
async def test_a_falling_natural_is_followed_down_with_no_floor():
    """No floor (2026-12-15): the natural falls 0.34 -> 0.25 and every replacement (at
    most every 3 s) sells at the fresh natural, below the signal's 0.34."""
    clock, r = _nat_runner()
    b, work = await _moving(r, -0.01)
    assert [round((t - START).total_seconds(), 2) for t, _ in b.submits] == [0, 3.0, 6.0, 9.0]
    assert [p for _, p in b.submits] == [0.34, 0.31, 0.28, 0.25]
    assert all(t["min_credit"] == 0.02 and "floor" not in t for t in work["tries"])


@pytest.mark.asyncio
async def test_a_natural_that_falls_then_recovers_is_followed_down_and_back_up():
    clock, r = _nat_runner()
    b = _TimedBroker(clock)
    quotes = {k: dict(v) for k, v in Q.items()}
    bids = iter([1.80, 1.79, 1.79, 1.86, 1.86, 1.86, 1.86])         # natural .32 .31 .31 .38
    r.broker = b

    async def reprice(attempt):
        quotes[SHORT]["bid"] = next(bids, 1.86)
        return r._entry_price(quotes, SHORT, LONG, attempt)
    await r._work_order(SHORT, LONG, 54, r._entry_price(Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=8), reprice, cancel_at_deadline=True)
    assert [p for _, p in b.submits] == [0.34, 0.31, 0.38]          # down, then back up


@pytest.mark.asyncio
async def test_the_natural_never_goes_below_min_credit():
    clock, r = _nat_runner()
    b = _TimedBroker(clock)
    thin = {SHORT: {**Q[SHORT], "bid": 1.49}, LONG: Q[LONG]}        # natural 0.01
    r.broker = b

    async def reprice(attempt):
        return r._entry_price(thin, SHORT, LONG, attempt)
    await r._work_order(SHORT, LONG, 54, r._entry_price(thin, SHORT, LONG, 0), True,
                        START + timedelta(seconds=5), reprice, cancel_at_deadline=True)
    assert [p for _, p in b.submits] == [0.02]


@pytest.mark.asyncio
async def test_the_entry_order_carries_the_book_to_the_latency_recorder(monkeypatch):
    from app.broker import latency
    seen = []
    real = latency.order_context

    def spy(**fields):
        seen.append(fields)
        return real(**fields)
    monkeypatch.setattr(latency, "order_context", spy)
    clock, r = _nat_runner()
    b = _TimedBroker(clock, fill_after=0.1)
    r.broker = b

    async def reprice(attempt):
        return r._entry_price(Q, SHORT, LONG, attempt)
    await r._work_order(SHORT, LONG, 54, r._entry_price(Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=5), reprice, cancel_at_deadline=True)
    assert seen[0]["natural_at_send"] == 0.34 and seen[0]["mid_at_send"] == 0.355
    assert seen[0]["legs"][1]["ask_size"] == 12


# --- end to end ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_day_enters_at_the_natural_and_still_closes_at_the_mid():
    """Fake quotes: short .44/.48, long .20/.22 - natural 0.22, mid 0.25."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["entry_price"] == "natural"
    assert broker.submits[0]["price"] == 0.22 and sess["data"]["filled_credit"] == 0.22
    assert sess["data"]["natural_credit"] == 0.22 and sess["data"]["observed_credit"] == 0.25
    assert "entry_floor" not in sess["data"]                       # no floor (2026-12-15)
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    assert closing_submits(broker)[0]["price"] == 0.25              # the close: mid debit


@pytest.mark.asyncio
async def test_a_missing_natural_all_day_waits_to_1500_and_never_trades():
    """"Wait until cutoff" (2026-12-15): bad quote data at the signal no longer skips;
    it is re-checked every second with no order, and never clearing ends the day
    unfilled at 15:00 (one warning, one alert)."""
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {SHORT: {"bid": None, "ask": .48, "mid": .46},
                   LONG: {"bid": .20, "ask": .22, "mid": .21}}
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo),
                    max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == (
        "entry_unfilled (no clean quote from the signal to 15:00: "
        "missing_option_quote; no order was sent)")
    assert broker.submits == []
    assert sess["data"]["entry_quote_wait"]["cleared"] is False
    assert len([m for m in r.journal if "no clean quote at the signal" in m]) == 1
    assert len([m for m in r.alerts if "no clean quote" in m]) == 1


class _BadThenGoodFeed(FakeFeed):
    """The first ``bad_reads`` option-quote reads return ``bad``; then GOOD."""
    def __init__(self, clock, bars, bad, bad_reads):
        super().__init__(clock, bars)
        self.bad, self.bad_reads, self.reads = bad, bad_reads, []

    async def option_quotes(self, occs, expiry, max_age=30.0):
        self.reads.append(self.clock.now())
        book = self.bad if len(self.reads) <= self.bad_reads else GOOD
        return {k: dict(v) for k, v in book.items() if v is not None}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad,why", [
    ({SHORT: None, LONG: {"bid": .20, "ask": .22, "mid": .21}}, "missing_option_quote"),
    ({SHORT: {"bid": .10, "ask": .12, "mid": .11},
      LONG: {"bid": .20, "ask": .22, "mid": .21}}, "nonpositive_credit_at_mid"),
    ({SHORT: {"bid": None, "ask": .48, "mid": .46},
      LONG: {"bid": .20, "ask": .22, "mid": .21}}, "missing_option_quote"),
])
async def test_bad_quote_data_at_the_signal_waits_then_enters_off_the_clean_read(bad, why):
    """A missing (stale/invalid) leg quote, a non-positive mid credit or a missing
    natural at 10:30: no order while bad, re-checked every second; at the first clean
    read (90 s later, past the old 10:40 grace) the first order goes at its natural."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _BadThenGoodFeed(clock, day_bars(), bad, bad_reads=90)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=15))
    sess = await store.get_session(KEY, DAY)
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert sess["status"] == "open" and entries[0] == 0.22
    assert sess["data"]["decided_at"] == feed.reads[90].isoformat()   # the clean read
    w = sess["data"]["entry_quote_wait"]
    assert (w["seconds"], w["reasons"], w["cleared"]) == (90.0, [why], True)
    assert all((b - a).total_seconds() == pytest.approx(1.0)
               for a, b in zip(feed.reads[:90], feed.reads[1:91]))   # every second
    assert r.alerts == []


LOW = {SHORT: {"bid": .20, "ask": .24, "mid": .22},       # clean, mid credit 0.01 < 0.02
       LONG: {"bid": .20, "ask": .22, "mid": .21}}


@pytest.mark.asyncio
async def test_a_clean_credit_below_min_credit_waits_then_enters_at_002_or_more():
    """"Keep waiting until 15:00" (2026-12-15): a clean mid credit 0.01 < 0.02 no longer
    stands down; it is re-checked every second and the first read with a credit >= 0.02
    (60 s later) prices the first order."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _BadThenGoodFeed(clock, day_bars(), LOW, bad_reads=60)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=15))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and [o["price"] for o in broker.submits][0] == 0.22
    wait = sess["data"]["entry_quote_wait"]
    assert wait["cleared"] is True and wait["reasons"] == ["credit_below_min"]
    assert wait["last"].startswith("credit_below_min (0.0100")
    assert sess["data"]["decided_at"] == feed.reads[60].isoformat()


@pytest.mark.asyncio
async def test_a_credit_below_min_credit_all_day_ends_unfilled_at_1500():
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {k: dict(v) for k, v in LOW.items()}
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo),
                    max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"].startswith(
        "entry_unfilled (no clean quote from the signal to 15:00: credit_below_min")
    assert broker.submits == [] and "no_trade:credit" not in sess["reason"]


# --- first-hour bars that arrive late or bad (user decision 2026-12-15) ------------------
class _LateBarsFeed(FakeFeed):
    """Until ``release`` the 10:29 bar is missing (or, with ``invalid``, has volume -1)."""
    def __init__(self, clock, bars, release, invalid=False):
        super().__init__(clock, bars)
        self.release, self.invalid = release, invalid
        self.last_ms = int((PLAN.entry - timedelta(minutes=1)).timestamp() * 1000)

    async def minute_bars(self, start, end):
        bars = await super().minute_bars(start, end)
        if self.release is not None and self.clock.now() >= self.release:
            return bars
        if self.invalid:
            return [{**b, "volume": -1} if b["time"] == self.last_ms else b for b in bars]
        return [b for b in bars if b["time"] != self.last_ms]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid,why", [(False, "missing_first_or_last_hour_minute"),
                                         (True, "invalid_first_hour")])
async def test_bad_first_hour_bars_wait_past_1040_then_enter_on_the_normal_signal(invalid, why):
    """The 10:29 bar is missing (or invalid) until 10:55, past the 10:40 grace: the
    entry re-checks every second (no order), never trips the late-start rule, then runs
    the normal signal on the 9:30-10:29 hour (green -> 650/649 put spread) and enters."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    release = PLAN.entry + timedelta(minutes=25)
    feed = _LateBarsFeed(clock, day_bars(), release, invalid=invalid)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=30))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and "missed" not in sess["reason"]
    assert (sess["data"]["signal"]["right"], sess["data"]["signal"]["short_strike"]) == ("P", 650.0)
    assert sess["data"]["entry_bars_wait"]["cleared"] is True
    assert sess["data"]["decided_at"] >= release.isoformat()
    assert len([m for m in r.journal if f"first-hour bars not usable yet ({why})" in m]) == 1


@pytest.mark.asyncio
async def test_first_hour_bars_never_usable_end_the_day_unfilled_at_1500():
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _LateBarsFeed(clock, day_bars(), release=None)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo),
                    max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == (
        "entry_unfilled (first-hour bars still not usable at 15:00: "
        "missing_first_or_last_hour_minute; no order was sent)")
    assert broker.submits == [] and sess["data"]["entry_bars_wait"]["cleared"] is False
    assert len([m for m in r.alerts if "first-hour bars still not usable" in m]) == 1
    assert len([m for m in r.journal if "first-hour bars not usable yet" in m]) == 1


@pytest.mark.asyncio
async def test_a_flat_first_hour_still_skips_at_once():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    bars = day_bars()
    first = next(b for b in bars if b["time"] == int(PLAN.open.timestamp() * 1000))
    last_ms = int((PLAN.entry - timedelta(minutes=1)).timestamp() * 1000)
    for b in bars:
        if b["time"] == last_ms:
            b["close"] = first["open"]                    # close == open: flat
    feed = FakeFeed(clock, bars)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == "no_trade:flat_first_hour"
    assert "entry_bars_wait" not in sess["data"] and broker.submits == []


@pytest.mark.asyncio
async def test_a_missing_natural_mid_session_keeps_the_resting_order():
    clock, r = _nat_runner()
    b = _TimedBroker(clock)
    r.broker = b

    async def reprice(attempt):
        return r._entry_price({SHORT: {**Q[SHORT], "bid": None}, LONG: Q[LONG]}, SHORT, LONG,
                              attempt)                          # no natural: None
    await r._work_order(SHORT, LONG, 54, r._entry_price(Q, SHORT, LONG, 0), True,
                        START + timedelta(seconds=6), reprice, cancel_at_deadline=True)
    assert [p for _, p in b.submits] == [0.34] and b.cancels == [6.0]


@pytest.mark.asyncio
async def test_a_signal_natural_below_min_credit_enters_at_min_credit():
    """Mid credit 0.05 (>= 0.02, so the signal stand-down passes) but natural 0.00: the
    day ENTERS - an order is sent at min_credit 0.02 - and, nothing
    filling it here, ends unfilled at 15:00 (not a stand-down skip). A MID below 0.02
    still skips at the signal, as before."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {SHORT: {"bid": .22, "ask": .30, "mid": .26},
                   LONG: {"bid": .20, "ask": .22, "mid": .21}}  # mid .05, natural .00
    broker = FakeBroker(feed, fill_open=False)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert "entry_floor" not in sess["data"] and broker.submits[0]["price"] == 0.02
    assert {o["price"] for o in broker.submits} == {0.02}         # never below min_credit
    assert sess["reason"].startswith("entry_unfilled")            # entered, not stood down


@pytest.mark.asyncio
async def test_a_live_day_follows_the_natural_below_the_signals():
    """Run level (the runner's own reprice closure): the signal's natural is 0.22; right
    after the first order the short's bid drops so the live natural is 0.18 (mid 0.23,
    not a stub). With no floor the order is replaced at 0.18; no floor is recorded."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed, fill_open=False)

    def natural_falls(n):
        if n == 1:
            feed.quotes[SHORT] = {"bid": .40, "ask": .48, "mid": .44}    # natural .18
    broker.on_submit = natural_falls
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert entries[0] == 0.22 and 0.18 in entries and min(entries) == 0.18
    assert "entry_floor" not in sess["data"]
    assert sess["reason"].startswith("entry_unfilled")        # never filled here; no stub skip


# --- the stub guard at the signal (user decision 2026-12-10) -----------------------------
STUB = {SHORT: {"bid": .30, "ask": .48, "mid": .46},     # short bid flashing low:
        LONG: {"bid": .20, "ask": .22, "mid": .21}}      # natural .08 vs mid .25
GOOD = {SHORT: {"bid": .44, "ask": .48, "mid": .46},     # natural .22 vs mid .25
        LONG: {"bid": .20, "ask": .22, "mid": .21}}


class _StubFeed(FakeFeed):
    """The first ``stub_reads`` option-quote reads return the stub, then the good book."""
    def __init__(self, clock, bars, stub_reads):
        super().__init__(clock, bars)
        self.stub_reads, self.reads = stub_reads, []

    async def option_quotes(self, occs, expiry, max_age=30.0):
        self.reads.append(self.clock.now())
        book = STUB if len(self.reads) <= self.stub_reads else GOOD
        return {k: dict(v) for k, v in book.items()}


async def _stub_day(stub_reads, entry_price="natural", until=None):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _StubFeed(clock, day_bars(), stub_reads)
    broker = FakeBroker(feed)
    alerts = []
    r = make(clock, feed, broker, entry_price=entry_price)
    real = r._alert

    async def alert(msg, *a, **k):
        alerts.append(msg)
        return await real(msg, *a, **k)
    r._alert = alert
    feed.runner = r
    await run_until(r, clock, until or PLAN.entry + timedelta(minutes=11), max_steps=400)
    return clock, feed, broker, alerts, await store.get_session(KEY, DAY)


@pytest.mark.asyncio
async def test_a_stub_that_clears_within_10s_enters_at_the_real_natural():
    clock, feed, broker, alerts, sess = await _stub_day(stub_reads=4)   # 1 at signal + 3 s
    assert sess["status"] == "open" and alerts == []
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert entries[0] == 0.22 and min(entries) == 0.22              # never the 0.08 stub
    assert (feed.reads[4] - feed.reads[0]).total_seconds() == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_a_stub_that_never_clears_waits_to_1500_with_no_order_and_no_skip():
    """User decision 2026-12-15 ("Keep waiting, never skip"): no stub skip at 10:30. The
    book stays stubbed: no order is ever sent, the reads go on every second until the
    15:00 entry deadline, and the day ends unfilled (one warning, one alert)."""
    from datetime import datetime, time
    clock, feed, broker, alerts, sess = await _stub_day(
        stub_reads=10**9, until=datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo))
    assert sess["status"] == "skipped"
    assert sess["reason"].startswith("entry_unfilled (no clean quote from the signal to 15:00: "
                                     "stub (natural 0.08 vs mid 0.250)")
    assert broker.submits == [] and len(alerts) == 1 and "stub (natural 0.08" in alerts[0]
    assert feed.reads[-1].strftime("%H:%M") == "14:59"         # read to the deadline
    assert len(feed.reads) > 4 * 3600                          # every second, ~4.5 h
    assert sess["data"]["entry_quote_wait"]["cleared"] is False
    warns = [m for m in feed.runner.journal if "no clean quote at the signal (stub" in m]
    assert len(warns) == 1


@pytest.mark.asyncio
async def test_a_stub_that_clears_after_a_minute_enters_at_the_fresh_natural():
    """Past the old 10 s limit: one warning at 10 s, no order while stubbed, then the
    first clean read (61 s) prices the first order at its natural 0.22."""
    clock, feed, broker, alerts, sess = await _stub_day(stub_reads=61)
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert sess["status"] == "open" and entries[0] == 0.22 and min(entries) == 0.22
    first_sent = sess["data"]["decided_at"]
    assert first_sent == feed.reads[61].isoformat()           # priced off the clean read
    w = sess["data"]["entry_quote_wait"]
    assert alerts == [] and (w["seconds"], w["reasons"], w["cleared"]) == (61.0, ["stub"], True)
    warns = [m for m in feed.runner.journal if "no clean quote at the signal (stub" in m]
    assert len(warns) == 1                                     # one, after 10 s


@pytest.mark.asyncio
async def test_a_normal_book_is_not_delayed_by_the_stub_guard():
    clock, feed, broker, alerts, sess = await _stub_day(stub_reads=0)
    first_order = next(o for o in broker.submits if o["opening"])
    assert first_order["price"] == 0.22 and len(feed.reads) >= 1
    assert sess["data"]["decided_at"] == feed.reads[0].isoformat()     # priced off read 1


@pytest.mark.asyncio
async def test_the_mid_rollback_has_no_stub_guard():
    clock, feed, broker, alerts, sess = await _stub_day(stub_reads=10_000, entry_price="mid")
    assert sess["status"] in ("open", "entering", "skipped")
    assert not sess["reason"].startswith("no_trade:stub_quote_at_signal")


def test_the_stub_guard_settings_are_validated():
    assert QqqSpreadParams().stub_gap == 0.05 and QqqSpreadParams().stub_wait_seconds == 10.0
    assert QqqSpreadParams(stub_gap=0).validate()
    assert QqqSpreadParams(stub_gap=0.6).validate()
    assert QqqSpreadParams(stub_wait_seconds=60).validate()


@pytest.mark.asyncio
async def test_no_floor_is_recorded_or_logged():
    """No floor (2026-12-15): tries carry min_credit, no entry_floor is stored and the
    'QQQ entry' journal line names no floor."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    tries = sess["data"]["entry_order"]["tries"]
    assert "entry_floor" not in sess["data"] and tries[0]["min_credit"] == 0.02
    line = next(m for m in r.journal if m.startswith("QQQ entry: sell"))
    assert "@ 0.22 credit (Alpaca paper)" in line and "floor" not in line


@pytest.mark.asyncio
async def test_the_mid_rollback_logs_no_floor():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed), entry_price="mid")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    line = next(m for m in r.journal if m.startswith("QQQ entry: sell"))
    assert "floor" not in line


# --- a stubbed book after the first order (user decision 2026-12-15) ---------------------
AFTER = {SHORT: {"bid": .42, "ask": .48, "mid": .45},    # natural .20 vs mid .24: real
         LONG: {"bid": .20, "ask": .22, "mid": .21}}


class _MidEntryStubFeed(FakeFeed):
    """GOOD until the first entry order is sent; then STUB for ``stub_seconds`` (forever
    when None); then AFTER (a real natural 0.20, below the signal's 0.22)."""
    def __init__(self, clock, bars, stub_seconds):
        super().__init__(clock, bars)
        self.stub_seconds, self.sent_at = stub_seconds, None

    async def option_quotes(self, occs, expiry, max_age=30.0):
        if self.sent_at is None:
            book = GOOD
        else:
            gone = (self.clock.now() - self.sent_at).total_seconds()
            book = STUB if self.stub_seconds is None or gone < self.stub_seconds else AFTER
        return {k: dict(v) for k, v in book.items()}


async def _mid_entry_stub_day(stub_seconds, until, improve_cents=0):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _MidEntryStubFeed(clock, day_bars(), stub_seconds)
    broker = FakeBroker(feed, fill_open=False)

    def first_sent(n):
        if feed.sent_at is None:
            feed.sent_at = clock.now()
    broker.on_submit = first_sent
    r = make(clock, feed, broker, entry_price="natural", improve_cents=improve_cents)
    await run_until(r, clock, until, max_steps=400)
    sess = await store.get_session(KEY, DAY)
    return r, broker, sess, [o["price"] for o in broker.submits if o["opening"]]


@pytest.mark.asyncio
async def test_a_stub_mid_entry_keeps_the_resting_order_then_follows_the_real_natural():
    """After the 0.22 order the book flashes a stub (natural 0.08 vs mid 0.25) for 20 s:
    the order is never replaced at the stub, it keeps resting, and once the book is real
    again (natural 0.20) it is replaced at 0.20 - below the signal's natural, no floor."""
    r, broker, sess, entries = await _mid_entry_stub_day(20, PLAN.entry + timedelta(minutes=2))
    assert entries == [0.22, 0.20]                           # never 0.08
    holds = sess["data"]["entry_stub_holds"]
    assert holds["count"] >= 15 and holds["first_at"] < holds["last_at"]
    stub_logs = [m for m in r.journal if "the book looks stubbed" in m]
    assert len(stub_logs) == 1 and "natural 0.08 vs mid 0.250" in stub_logs[0]
    assert "entry_stub_active" not in sess["data"]          # cleared once the book is real


@pytest.mark.asyncio
async def test_a_stub_that_lasts_all_day_never_skips_before_1500():
    """The book stays stubbed after the first order: the 0.22 order rests until the 15:00
    entry deadline (no replacement, no stub skip), then the day ends unfilled."""
    from datetime import datetime, time
    r, broker, sess, entries = await _mid_entry_stub_day(
        None, datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo))
    assert entries == [0.22]
    assert sess["status"] == "skipped" and sess["reason"].startswith("entry_unfilled")
    assert "stub" not in sess["reason"]
    cancels = [m for m in r.journal if "stub" in m and "skip" in m]
    assert cancels == []


class _ScheduleFeed(FakeFeed):
    """Books by seconds since the first entry order: [(until_s, book), ...], then the last."""
    def __init__(self, clock, bars, schedule):
        super().__init__(clock, bars)
        self.schedule, self.sent_at, self.override = schedule, None, None

    async def option_quotes(self, occs, expiry, max_age=30.0):
        if self.override is not None:
            book = self.override
        elif self.sent_at is None:
            book = GOOD
        else:
            gone = (self.clock.now() - self.sent_at).total_seconds()
            book = next((b for until, b in self.schedule if gone < until), self.schedule[-1][1])
        return {k: dict(v) for k, v in book.items()}


@pytest.mark.asyncio
async def test_each_stubbed_stretch_warns_once_and_counts_only_stubbed_reads():
    """STUB 5 s, real 5 s, STUB 5 s, real: two warnings (one per stretch); the count is
    the stubbed reads only; never priced at the stub."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _ScheduleFeed(clock, day_bars(), [(5, STUB), (10, AFTER), (15, STUB), (10**9, AFTER)])
    broker = FakeBroker(feed, fill_open=False)
    reads = []
    real = feed.option_quotes

    async def counting(occs, expiry, max_age=30.0):
        book = await real(occs, expiry, max_age)
        reads.append(book[SHORT]["bid"] == STUB[SHORT]["bid"])
        return book
    feed.option_quotes = counting

    def first_sent(n):
        if feed.sent_at is None:
            feed.sent_at = clock.now()
    broker.on_submit = first_sent
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    sess = await store.get_session(KEY, DAY)
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert 0.08 not in entries and entries[:2] == [0.22, 0.20]
    assert len([m for m in r.journal if "the book looks stubbed" in m]) == 2
    assert sess["data"]["entry_stub_holds"]["count"] == sum(reads)


class _Once429Broker(FakeBroker):
    """Refuses the first replacement entry order with a 429; the book turns stubbed
    during the backoff (the feed's override), so the resend's re-price reads a stub."""
    def __init__(self, feed, **kw):
        super().__init__(feed, **kw)
        self.refused = []

    async def submit_spread(self, s, l, qty, price, opening, **kw):
        opens = [o for o in self.submits if o["opening"]]
        if opening and len(opens) == 1 and not self.refused:
            self.refused.append(price)
            self.feed.override = STUB
            return {"transmitted": False, "http_status": 429, "detail": "rate limited"}
        return await super().submit_spread(s, l, qty, price, opening)


@pytest.mark.asyncio
async def test_a_429_resend_during_a_stub_waits_for_a_real_price():
    """The first replacement (at the real natural 0.20) is refused with a 429 and the
    book stubs during the backoff: nothing goes out until the book is real again - never at
    the stub natural 0.08, and never at a price that is no longer the market's."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _ScheduleFeed(clock, day_bars(), [(10**9, AFTER)])
    broker, at = _Once429Broker(feed, fill_open=False), []
    broker.feed = feed

    def first_sent(n):
        at.append(clock.now())
        if feed.sent_at is None:
            feed.sent_at = clock.now()
    broker.on_submit = first_sent
    real, read = PLAN.entry + timedelta(minutes=1), feed.option_quotes

    async def quotes(*a, **kw):
        if clock.now() >= real:
            feed.override = None
        return await read(*a, **kw)
    feed.option_quotes = quotes
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=2), max_steps=400)
    entries = [o["price"] for o in broker.submits if o["opening"]]
    assert broker.refused == [0.20] and entries[:2] == [0.22, 0.20]
    assert at[1] >= real and 0.08 not in entries


# --- review of the waits (2026-12-15): chained, edge, restart, half day, guards ----------
class _SeqFeed(FakeFeed):
    """Books in sequence: [(reads, book), ...]; the last book after that. ``slow`` is
    how long each read takes on the runner's clock (a stale leg waits for a fresh tick)."""
    def __init__(self, clock, bars, seq, slow=0.0, clean_at=None):
        super().__init__(clock, bars)
        self.seq, self.slow, self.clean_at, self.reads = seq, slow, clean_at, []

    async def option_quotes(self, occs, expiry, max_age=30.0):
        started = self.clock.now()
        self.reads.append(started)
        if self.slow:
            await self.clock.sleep(self.slow)
        if self.clean_at is not None:
            book = GOOD if started >= self.clean_at else LOW
        else:
            n, book = len(self.reads), self.seq[-1][1]
            for count, b in self.seq:
                if n <= count:
                    book = b
                    break
                n -= count
        return {k: dict(v) for k, v in book.items() if v is not None}


@pytest.mark.asyncio
async def test_a_stub_that_clears_onto_a_low_credit_keeps_waiting():
    """CONFIRMED in review: a stub must not clear onto a read that fails the data gates.
    5 stub reads, then 5 clean-but-0.01-credit reads, then GOOD: the first order is
    priced off GOOD, never at the 0.02 minimum on a 0.01 credit."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(5, STUB), (5, LOW), (1, GOOD)])
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert [o["price"] for o in broker.submits][0] == 0.22
    assert sess["data"]["decided_at"] == feed.reads[10].isoformat()
    assert sess["data"]["entry_quote_wait"]["reasons"] == ["stub", "credit_below_min"]


@pytest.mark.asyncio
async def test_a_slow_read_that_ends_past_the_edge_never_sends():
    """CONFIRMED in review: the deadline is checked AFTER each read. Reads take 3 s and
    the data turns clean for a read started at 14:59:44: it ends 14:59:47, past the
    14:59:45 edge (15:00 minus reprice_seconds), so the day ends unfilled, no order."""
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    clean_at = datetime.combine(DAY, time(14, 59, 43), PLAN.entry.tzinfo)
    feed = _SeqFeed(clock, day_bars(), [], slow=3.0, clean_at=clean_at)
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    await run_until(r, clock, datetime.combine(DAY, time(15, 2), PLAN.entry.tzinfo),
                    max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert feed.reads[-1] >= clean_at                       # a clean read did happen
    assert broker.submits == [] and sess["reason"].startswith("entry_unfilled (no clean quote")


@pytest.mark.asyncio
async def test_a_restart_during_a_data_wait_resumes_it_instead_of_missing_the_day():
    """CONFIRMED in review: a wait that began in time is saved (entry_waiting), so a
    crash at 11:00 and a fresh runner resume the wait - not "missed" as a late start."""
    from types import SimpleNamespace
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])

    async def fund(day):                                   # the live sizing path
        return SimpleNamespace(snapshot_date=day, equity=100_000.0, percent=50.0,
                               fund=50_000.0, position=1, per_unit=1_000.0)
    crash_at = PLAN.entry + timedelta(minutes=30)
    real = feed.option_quotes

    async def crashing(occs, expiry, max_age=30.0):
        if clock.now() >= crash_at and not getattr(feed, "crashed", False):
            feed.crashed = True
            raise RuntimeError("worker died")
        return await real(occs, expiry, max_age)
    feed.option_quotes = crashing
    broker = FakeBroker(feed)
    r1 = make(clock, feed, broker, entry_price="natural")
    r1.fund_fn = fund
    with pytest.raises(RuntimeError):
        await run_until(r1, clock, PLAN.entry + timedelta(minutes=40))
    assert (await store.get_session(KEY, DAY))["data"]["entry_waiting"]["kind"] == "data"
    feed.seq = [(1, GOOD)]                                  # clean from now on
    r2 = make(clock, feed, broker, entry_price="natural")    # a fresh runner, 11:00
    r2.fund_fn = fund
    await run_until(r2, clock, crash_at + timedelta(minutes=5))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and "missed" not in sess["reason"]
    assert [o["price"] for o in broker.submits][0] == 0.22


@pytest.mark.asyncio
async def test_a_half_day_wait_ends_at_its_own_deadline():
    """The waits use _entry_deadline (min(15:00, the final close)): a 12:50 half-day
    deadline ends a wait that never clears at 12:50, not 15:00."""
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    r._entry_deadline = lambda plan: datetime.combine(DAY, time(12, 50), PLAN.entry.tzinfo)
    await run_until(r, clock, datetime.combine(DAY, time(12, 55), PLAN.entry.tzinfo),
                    max_steps=400)
    sess = await store.get_session(KEY, DAY)
    assert sess["reason"].startswith("entry_unfilled (no clean quote from the signal to 12:50")
    assert feed.reads[-1] < datetime.combine(DAY, time(12, 50), PLAN.entry.tzinfo)
    assert broker.submits == []


@pytest.mark.asyncio
async def test_the_entry_guards_are_re_checked_after_a_long_wait():
    """CONFIRMED in review: a guard that starts refusing during the wait (e.g. the
    daemon's paper copy) is honoured before the first order."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(60, LOW), (1, GOOD)])
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, entry_price="natural")
    r.entry_guard_fn = lambda: ("spreadlive's Alpaca paper copy is on"
                                if clock.now() >= PLAN.entry + timedelta(seconds=30) else None)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == "spreadlive's Alpaca paper copy is on"
    assert broker.submits == []


# --- CODE REVIEWER B1: a deliberate pause/stop/kill ends a saved wait ----------------------
async def _waiting_then_crash(clock, feed, crash_at):
    """Run a runner into a data wait (LOW credit) and stop it at ``crash_at`` - the same
    cancellation a pause, stop or kill does to the worker."""
    real = feed.option_quotes

    async def stopping(occs, expiry, max_age=30.0):
        if clock.now() >= crash_at and not getattr(feed, "stopped", False):
            feed.stopped = True
            raise RuntimeError("worker cancelled")
        return await real(occs, expiry, max_age)
    feed.option_quotes = stopping
    broker = FakeBroker(feed)
    r1 = make(clock, feed, broker, entry_price="natural")
    with pytest.raises(RuntimeError):
        await run_until(r1, clock, crash_at + timedelta(minutes=5))
    assert (await store.get_session(KEY, DAY))["data"]["entry_waiting"]
    return broker


async def _ensure_state():
    """The strategy_state row every registered strategy has in production (QQQ is
    managed_exit since 2026-12-16, so pause() writes its status)."""
    from app.db.base import session_scope
    from app.db.models import StrategyState
    async with session_scope() as s:
        if await s.get(StrategyState, KEY) is None:
            s.add(StrategyState(key=KEY, name="QQQ", status="active"))


def _strat(monkeypatch):
    from app.services import strategy_summary
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    monkeypatch.setattr(strategy_summary, "today_et", lambda: DAY)
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    return strat


async def _start_later(clock, feed, broker, at):
    """Start pressed later the same day, with clean quotes: must not enter."""
    clock.t = at
    feed.seq = [(1, GOOD)]
    r2 = make(clock, feed, broker, entry_price="natural")
    await run_until(r2, clock, at + timedelta(minutes=5))
    return await store.get_session(KEY, DAY)


@pytest.mark.asyncio
async def test_a_pause_during_the_entry_wait_ends_it_and_a_later_start_never_enters(monkeypatch):
    from datetime import datetime, time
    from app.services import strategy_controls
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])
    broker = await _waiting_then_crash(clock, feed, PLAN.entry + timedelta(minutes=5))
    strat = _strat(monkeypatch)
    await _ensure_state()
    out = await strategy_controls.pause(strat)              # the real UI Pause/Stop path
    assert out["status"] == "stopped"
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and sess["reason"] == (
        "strategy paused or stopped during the entry wait (no order was sent)")
    sess = await _start_later(clock, feed, broker,
                              datetime.combine(DAY, time(14, 0), PLAN.entry.tzinfo))
    assert sess["status"] == "skipped" and broker.submits == []   # no late entry


@pytest.mark.asyncio
async def test_the_kill_switch_ends_the_entry_wait(monkeypatch):
    import inspect
    from datetime import datetime, time
    from app.routers import dashboard
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])
    broker = await _waiting_then_crash(clock, feed, PLAN.entry + timedelta(minutes=5))
    strat = _strat(monkeypatch)
    monkeypatch.setattr("app.strategies.registry.list_strategies", lambda: [strat])
    await dashboard._end_entry_waits()
    src = inspect.getsource(dashboard.kill_switch)
    assert src.index("await _end_entry_waits()") < src.index("_index_legs_still_held")  # first
    sess = await store.get_session(KEY, DAY)
    assert sess["reason"] == "kill switch during the entry wait (no order was sent)"
    sess = await _start_later(clock, feed, broker,
                              datetime.combine(DAY, time(14, 0), PLAN.entry.tzinfo))
    assert sess["status"] == "skipped" and broker.submits == []


@pytest.mark.asyncio
async def test_end_entry_wait_leaves_other_days_alone(monkeypatch):
    """No saved wait (or an order already sent): the hook changes nothing."""
    strat = _strat(monkeypatch)
    sess = await store.create_session(KEY, DAY)
    assert await strat.end_entry_wait("paused") == []
    sess["data"].update(entry_waiting={"kind": "data"}, entry_order={"status": "working"})
    await store.save(sess)
    assert await strat.end_entry_wait("paused") == []
    assert (await store.get_session(KEY, DAY))["status"] == "pending"


@pytest.mark.asyncio
async def test_a_crash_still_resumes_and_a_resume_retries_the_fund_read():
    """Only a deliberate stop ends a wait; a crash resumes it. On resume after 10:40 the
    fund read gets its own grace window (CODE REVIEWER nit 1): one failed read retries."""
    from types import SimpleNamespace
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])
    crash_at = PLAN.entry + timedelta(minutes=30)
    broker = await _waiting_then_crash(clock, feed, crash_at)
    calls = []

    async def fund(day):
        calls.append(clock.now())
        if len(calls) == 1:
            return None                                       # one failed read
        return SimpleNamespace(snapshot_date=day, equity=100_000.0, percent=50.0,
                               fund=50_000.0, position=1, per_unit=1_000.0)
    feed.seq = [(1, GOOD)]
    r2 = make(clock, feed, broker, entry_price="natural")
    r2.fund_fn = fund
    await run_until(r2, clock, clock.now() + timedelta(minutes=5))
    sess = await store.get_session(KEY, DAY)
    assert len(calls) == 2 and sess["status"] == "open"


@pytest.mark.asyncio
async def test_a_resume_after_the_deadline_says_so():
    """CODE REVIEWER nit 2: a resumed wait that is already past the edge reports it."""
    from datetime import datetime, time
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = _SeqFeed(clock, day_bars(), [(10**9, LOW)])
    broker = await _waiting_then_crash(clock, feed, PLAN.entry + timedelta(minutes=5))
    sess = await _start_later(clock, feed, broker,
                              datetime.combine(DAY, time(15, 10), PLAN.entry.tzinfo))
    assert sess["reason"] == ("entry_unfilled (no clean quote from the signal to 15:00: "
                              "resumed after the entry deadline; no order was sent)")
    assert broker.submits == []


@pytest.mark.asyncio
async def test_a_failing_end_entry_wait_still_reports_the_stop(monkeypatch):
    """BACKEND nit: the worker is already stopped, so a failing hook must not turn the
    user's Stop into an error; it is logged at error level in the journal instead."""
    from app.services import strategy_controls
    strat = _strat(monkeypatch)
    logged = []

    async def boom(reason):
        raise RuntimeError("db hiccup")

    async def log_event(msg, **kw):
        logged.append((msg, kw.get("level")))
    strat.end_entry_wait = boom
    monkeypatch.setattr(strategy_controls, "log_event", log_event)
    await _ensure_state()
    out = await strategy_controls.pause(strat)
    assert out["status"] == "stopped"
    assert any("Could not end the saved entry wait" in m and lvl == "error" for m, lvl in logged)


@pytest.mark.asyncio
async def test_a_failing_end_entry_wait_in_the_kill_path_is_journaled(monkeypatch):
    """BACKEND nit: like pause(), a failure in the kill path also writes an error-level
    journal line for the strategy, not only the server log; other strategies still run."""
    from app.routers import dashboard
    strat = _strat(monkeypatch)
    ran, logged = [], []

    async def boom(reason):
        raise RuntimeError("db hiccup")

    class Other:
        key = "other"

        async def end_entry_wait(self, reason):
            ran.append(reason)
            return []

    async def log_event(msg, **kw):
        logged.append((msg, kw.get("level"), kw.get("strategy_key")))
    strat.end_entry_wait = boom
    monkeypatch.setattr("app.strategies.registry.list_strategies", lambda: [strat, Other()])
    monkeypatch.setattr("app.services.journal.log_event", log_event)
    await dashboard._end_entry_waits()
    assert ran == ["kill switch during the entry wait (no order was sent)"]
    assert ("Could not end the saved entry wait; check the session before starting again",
            "error", KEY) in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_pause_ends_the_entry_wait_on_every_path_incl_managed_exit(monkeypatch, running):
    """The Strategy section's catch: a managed_exit strategy whose worker runs with an
    unfinished session takes pause()'s early return. The hook is called on that path too
    (running=True), and after stop_worker on the other (running=False)."""
    from app.db.base import session_scope
    from app.db.models import StrategyState
    from app.engine.manager import engine_manager
    from app.services import strategy_controls

    class ManagedExit:
        key, name, universe, managed_exit = "fly_test", "Fly", ["XSP"], True

        def __init__(self):
            self.calls = []

        async def has_unfinished_session(self):
            return True

        async def end_entry_wait(self, reason):
            self.calls.append(reason)
            return ["2026-11-23"]

        def manage_existing(self):
            async def idle():
                return None
            return idle()
    strat = ManagedExit()
    strat.key = f"fly_test_{running}"                    # strategy_state isn't reset per test
    async with session_scope() as s:
        s.add(StrategyState(key=strat.key, name=strat.name, status="active"))
    monkeypatch.setattr(engine_manager, "is_running", lambda key: running)

    async def stop_worker(key):
        return False

    async def start_worker(key, coro):
        coro.close()
    monkeypatch.setattr(engine_manager, "stop_worker", stop_worker)
    monkeypatch.setattr(engine_manager, "start_worker", start_worker)
    await _ensure_state()
    out = await strategy_controls.pause(strat)
    assert out["status"] == "exiting"
    assert strat.calls == ["strategy paused or stopped during the entry wait (no order was sent)"]


async def _db_down(*a, **k):
    raise RuntimeError("database is locked")


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_the_kill_switch_completes_when_the_hook_and_the_journal_both_fail(monkeypatch):
    """BACKEND blocker: when the DB fails the hook it fails the journal write too. The
    kill switch must still close the ledger, mark strategies stopped and return its
    report - the entry-wait cleanup never raises."""
    from app.engine.manager import KillReport
    from app.routers import dashboard
    strat = _strat(monkeypatch)
    strat.end_entry_wait = _db_down
    monkeypatch.setattr("app.strategies.registry.list_strategies", lambda: [strat])
    monkeypatch.setattr("app.services.journal.log_event", _db_down)

    async def kill_all(flatten=None):
        from datetime import datetime, timezone
        return KillReport(killed=True, started_at=datetime.now(timezone.utc))
    closed = []

    async def close_open_trades(**kw):
        closed.append(kw)
        return 0

    async def held(**kw):
        return None
    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "close_open_trades", close_open_trades)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    out = await dashboard.kill_switch()
    assert closed and "strategies_stopped" in out and "trades_closed" in out


@pytest.mark.asyncio
async def test_stop_succeeds_when_the_hook_and_the_journal_both_fail(monkeypatch):
    from app.services import strategy_controls
    strat = _strat(monkeypatch)
    strat.end_entry_wait = _db_down
    monkeypatch.setattr(strategy_controls, "log_event", _db_down)
    out = await strategy_controls._end_entry_wait(strat)      # the pause() cleanup step
    assert out is None


@pytest.mark.asyncio
async def test_pause_returns_stopped_when_the_hook_and_the_journal_both_fail(monkeypatch):
    """Through the real pause(): the user's Stop still reports "stopped"."""
    from app.services import strategy_controls
    strat = _strat(monkeypatch)
    strat.end_entry_wait = _db_down
    real = strategy_controls.log_event

    async def log_event(msg, **kw):
        if "Could not end the saved entry wait" in msg:
            raise RuntimeError("database is locked")
        return await real(msg, **kw)
    monkeypatch.setattr(strategy_controls, "log_event", log_event)
    await _ensure_state()
    out = await strategy_controls.pause(strat)
    assert out["status"] == "stopped"
