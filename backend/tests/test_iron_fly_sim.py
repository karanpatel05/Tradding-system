"""XSP iron fly runner on simulated time: a fake feed (Black-Scholes mids, scripted spot
paths, per-symbol quote overrides, a scripted cash settlement value) and the real
AlpacaFlyExecutor on a fake Alpaca (tests/fly_fakes.py; one fake broker per test, shared
across restarts), store and DB.

These exercise the full live code path (entry, per-leg stops incl. gap-through, the cash
settlement of surviving legs, pre-close flatten, guards, breakers, restart/kill
recovery, multi-session) without network. (Until ADR-0013 this harness ran the
physically settled SPY fly; it now runs XSP, the only fly.)
They are NOT a substitute for a paper run over real sessions.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_fly.db ../.venv/bin/python -m pytest tests/test_iron_fly_sim.py
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.db.base import init_db, session_scope
from app.db.models import SystemFlag, TradeRecord, IronFlySession
from app.options.blackscholes import bs_price
from app.strategies.iron_fly import calendar as cal
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.executor import OrderResult
from tests import fly_fakes
from tests.fly_fakes import TestExec, occ_for, stub_expiry
from app.strategies.iron_fly.feed import Contract, Quote, Spot
from app.strategies.iron_fly.params import IronFlyParams
from app.strategies.iron_fly.runner import IronFlyRunner, reconcile_session

ET = ZoneInfo("America/New_York")
KEY = "xsp_iron_fly"
D = date(2026, 11, 23)                      # a Monday, regular session


def at(d: date, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm, ss), tzinfo=ET)


def _awaits(fut, task, depth: int = 0) -> bool:
    """True when ``fut`` (what a task is suspended on) is ``task``, or an
    ``asyncio.gather`` that includes it.

    ``Task._fut_waiter`` is a private CPython attribute (both the C and the Python Task
    expose it). ``await task`` and ``await asyncio.wait_for(task, …)`` suspend on the task
    itself; ``asyncio.gather`` suspends on a future whose ``_children`` are the gathered
    tasks. Anything else (``asyncio.wait``, a future the runner resolves) isn't
    recognised: then the hold is never lifted by that await, and SimClock.HOLD_LIMIT
    fails the test loudly rather than letting it hang. The same happens if a future
    Python drops ``_fut_waiter``: getattr gives None. tests/test_sim_clock.py pins all
    of this."""
    if fut is None or depth > 4:
        return False
    if fut is task:
        return True
    return any(_awaits(child, task, depth + 1) for child in getattr(fut, "_children", ()))


class SimClock:
    """Simulated time: ``sleep`` advances it instantly.

    A runner task on this clock advances sim time as fast as the event loop lets it, and
    it keeps going while the test awaits real I/O such as a DB read. On a slow machine (a
    CI runner) it then gets past a window the test is still setting up (quote overrides,
    fake-broker state). ``hold_at(t)`` stops that: a runner's sleep that reaches ``t``
    waits. The hold ends at ``release()``, at the next ``hold_at``, or when the test task
    that set it awaits the runner task (``await task``). The busy-wait helpers
    (``_run_to`` and friends) set it, so a test sees the runner parked where the helper
    stopped. A hold left in place for HOLD_LIMIT seconds of real time fails the runner
    rather than hanging the suite."""

    HOLD_LIMIT = 30.0

    def __init__(self, start: datetime) -> None:
        self.t = start
        self._hold: datetime | None = None
        self._holder: asyncio.Task | None = None
        self._gen = 0       # bumped by every hold/release: a parked sleep that sees it
                            # change takes its step even if a new hold is already set

    def now(self) -> datetime:
        return self.t

    def hold_at(self, t: datetime) -> None:
        self._hold, self._holder = t, asyncio.current_task()
        self._gen += 1

    def release(self) -> None:
        self._hold = self._holder = None
        self._gen += 1

    def _held(self) -> bool:
        if self._hold is None or self.t < self._hold:
            return False
        me, holder = asyncio.current_task(), self._holder
        # Never park the test itself (it may call runner methods directly), and let
        # the runner go once the test is done or is waiting for this runner.
        if holder is None or me is holder or holder.done() \
                or _awaits(getattr(holder, "_fut_waiter", None), me):
            self.release()
            return False
        return True

    async def sleep(self, s: float) -> None:
        self.t = self.t + timedelta(seconds=max(0.0, s))
        await asyncio.sleep(0)
        loop, started, gen = asyncio.get_running_loop(), None, self._gen
        while self._gen == gen and self._held():
            started = loop.time() if started is None else started
            if loop.time() - started > self.HOLD_LIMIT:
                raise AssertionError(f"SimClock held at {self._hold} for {self.HOLD_LIMIT:g}s "
                                     "of real time: the test never released it")
            await asyncio.sleep(0.002)          # real time: lets the test's I/O finish


class FakeFeed:
    """Spot from ``path(t)``; option mids from Black-Scholes on that spot with time to
    the close; bid/ask = mid -/+ half_spread. ``overrides[(role_symbol)] = fn(t)``
    returning (bid, ask), (bid, ask, receive_ts) or None replaces a quote (gaps, wide
    spreads, frozen feeds). XSP symbols; the cash settlement value is ``path(close)`` once
    the close has passed (None while ``settle_none``)."""

    root = "XSP"                                    # the fake Alpaca resolves XSP OCCs

    def __init__(self, clock, path, *, iv=0.30, half_spread=0.02, has_expiry=True,
                 spot_stale_until: datetime | None = None, needs_subscribe=False,
                 settle_none=False) -> None:
        self.settle_none = settle_none
        self.settle_reads: list[datetime] = []
        self.needs_subscribe = needs_subscribe      # like the live cache: no sub, no quote
        self.subscribed: set[str] = set()
        self.clock, self.path, self.iv, self.hs = clock, path, iv, half_spread
        self.has_expiry = has_expiry
        self.spot_stale_until = spot_stale_until
        self.overrides: dict[str, object] = {}
        self.meta: dict[str, tuple[str, float, date]] = {}
        self._closes: dict[date, datetime] = {}

    def sym(self, d: date, right: str, k: float) -> str:
        return f".XSP{d:%y%m%d}{right}{k:g}"

    async def contracts(self, ticker, expiry):
        if not self.has_expiry:
            return []
        s0 = round(self.path(at(expiry, 9, 45)))
        out = []
        for k in range(s0 - 40, s0 + 41):
            for r in ("C", "P"):
                sym = self.sym(expiry, r, k)
                self.meta[sym] = (r, float(k), expiry)
                out.append(Contract(r, float(k), sym, occ_for(expiry, r, k, self.root)))
        return out

    async def settlement_price(self, ticker, d, close_dt, now):
        self.settle_reads.append(now)
        if self.settle_none or now < close_dt:
            return None
        return self.path(close_dt)

    async def subscribe(self, symbols):
        self.subscribed.update(symbols)

    def data_ready(self):
        return True

    def spot(self, ticker):
        now = self.clock.now()
        ts = now
        if self.spot_stale_until and now < self.spot_stale_until:
            ts = now - timedelta(seconds=60)
        return Spot(self.path(now), ts)

    def quote(self, symbol):
        if self.needs_subscribe and symbol not in self.subscribed:
            return None
        now = self.clock.now()
        fn = self.overrides.get(symbol)
        if fn is not None:
            o = fn(now)
            if o is not None:
                # (bid, ask[, receive_ts[, bid_size, ask_size]])
                return Quote(o[0], o[1], o[2] if len(o) > 2 and o[2] is not None else now,
                             *o[3:5])
        r, k, exp = self.meta[symbol]
        close = self._closes.get(exp)
        if close is None:       # one calendar lookup per expiry, not one per quote
            close = self._closes[exp] = cal.close_time(exp)
        T = max((close - now).total_seconds(), 0) / (365 * 24 * 3600)
        m = bs_price(self.path(now), k, T, self.iv, 0.0, r)
        return Quote(max(0.0, round(m - self.hs, 2)), round(m + self.hs, 2), now)


# The fakes' natural is 0.08 below the mid; these runner tests pin the earlier
# 0/0.05/0.10 entry ladder so they enter. The live entry rule (5x mid, -0.01, hold
# -0.02) is covered by tests/test_fly_mid_entry.py on the real defaults.
ENTRY_LADDER = dict(entry_mid_tries=1, entry_reprice_step=0.05, max_entry_concession=0.10)
P = IronFlyParams(monitor_interval=2.0, fees_per_contract=1.0, **ENTRY_LADDER)    # XSP: hold to settlement
# Pre-close mode: every leg is closed by order 30 minutes before the bell.
PRE = replace(P, close_before_settlement=True, flatten_minutes_before_close=30.0)


def flat(level=600.2):
    return lambda t: level


def ramp(t0: datetime, t1: datetime, a: float, b: float):
    def f(t):
        if t <= t0:
            return a
        if t >= t1:
            return b
        return a + (b - a) * (t - t0).total_seconds() / (t1 - t0).total_seconds()
    return f


def bid_wings_late(feed, d=D, body=600, *, after=None):
    """Near the close the model gives 10-point wings no bid. A one-cent bid lets a
    pre-close flatten sell them."""
    after = after or at(d, 15, 0)
    for right, k in (("C", body + 10), ("P", body - 10)):
        feed.overrides[feed.sym(d, right, k)] = lambda t: (0.01, 0.05) if t >= after else None


def make(clock, feed, params=P, *, equity=5000.0, executor=None, alerts=None):
    async def cap():
        return equity

    async def alert(kind, msg, data=None):
        if alerts is not None:
            alerts.append((kind, msg))

    return IronFlyRunner(KEY, params, feed, executor or TestExec(feed, clock), clock,
                         equity_fn=cap, alert_fn=alert)


async def _clean():
    async with session_scope() as s:
        await s.execute(delete(IronFlySession))
        await s.execute(delete(TradeRecord).where(TradeRecord.strategy_key == KEY))
        await s.execute(delete(SystemFlag).where(SystemFlag.key == store.HALT_FLAG))


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    await init_db()
    fly_fakes.reset()                    # a fresh fake Alpaca for every test
    stub_expiry(monkeypatch)             # guard: the cash-settled fly never reads expiry records
    await _clean()
    yield
    await _clean()                       # leave no fly rows for later test files


async def trades():
    async with session_scope() as s:
        return (await s.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY).order_by(TradeRecord.id))).scalars().all()


def leg(s, role):
    return next(l for l in s["legs"] if l["role"] == role)


def entry_fills(s):
    return [f for f in s["fills"] if f["kind"] == "entry"]


async def book_next_morning(runner, clock, monkeypatch, d=D):
    """The next morning's start books any day still unsettled from the settlement value
    (a no-op when the day already settled at its close)."""
    nxt = d + timedelta(days=1)
    clock.t = max(clock.t, at(nxt, 8, 0))
    await runner.recover_stale(nxt)
    return await store.get_session(KEY, d)


async def assert_booked(s):
    """A session booked at the cash settlement: its P&L is the fill cash (settlement
    fills at intrinsic) less fees, the fee ledger adds up, and every leg's TradeRecord
    is closed with a P&L that sums to the session's (stopped legs keep their own stop
    P&L)."""
    assert s["status"] == "settled", s["reason"]
    assert s["settlement_price"] is not None
    assert s["fees"] == pytest.approx(sum(f["fee"] for f in s["fills"]))
    assert s["realized_pnl"] == pytest.approx(L.option_premium_cash(s["fills"]) - s["fees"],
                                              abs=0.01)
    trs = await trades()
    assert trs and all(t.status == "closed" for t in trs)
    assert sum(t.pnl for t in trs) == pytest.approx(s["realized_pnl"], abs=0.02)


# --- full days ---------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _settlement_activities(scripted_no_activities):
    """The next-day settlement true-up's Alpaca read is scripted as "nothing posted"
    here (tests/test_xsp_settlement_trueup.py covers it)."""
    return scripted_no_activities

@pytest.mark.asyncio
async def test_quiet_day_holds_to_expiry_and_books_the_credit(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    runner = make(clock, FakeFeed(clock, flat(600.0)))
    s = await runner.run_session(D)
    # Held through the bell: every leg settles at intrinsic against the close (600.0).
    assert s["status"] == "settled", s["reason"]
    assert s["settlement_price"] == pytest.approx(600.0)
    assert s["body_strike"] == 600.0
    assert [(l["role"], l["strike"]) for l in s["legs"]] == [
        ("short_call", 600.0), ("short_put", 600.0), ("long_call", 610.0), ("long_put", 590.0)]
    # Prices each 1 s try from the live mid (0.00, 0.05, 0.10 off it); the fake's natural
    # is 0.08 below the mid, so the third try fills.
    assert at(D, 9, 45) <= s["entry_time"] <= at(D, 9, 45, 35)
    assert all(l["status"] == "settled" for l in s["legs"])
    assert {f["kind"] for f in s["fills"]} == {"entry", "settle"}  # nothing closed by order
    assert s["max_loss"] == pytest.approx((10 - s["net_credit"]) * 100, abs=0.01)
    # Entry filled at the natural (pessimistic) and slippage vs mid was logged per fill.
    assert all(f["slippage_vs_mid"] == pytest.approx(0.02) for f in entry_fills(s))
    trs = await trades()
    assert len(trs) == 4 and all(t.transmitted for t in trs)
    # All four settle worthless at 600.0: the day books the whole credit less the 4
    # entry fees (cash settlement charges none). The next start changes nothing.
    s = await book_next_morning(runner, clock, monkeypatch)
    await assert_booked(s)
    assert s["realized_pnl"] == pytest.approx(s["net_credit"] * 100 - 4.0, abs=0.02)
    assert s["realized_pnl"] > 0
    assert len(await trades()) == 4


@pytest.mark.asyncio
async def test_one_short_stops_other_runs_wings_held(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    runner = make(clock, FakeFeed(clock, path))
    s = await runner.run_session(D)
    sc, sp, lc, lp = (leg(s, r) for r in L.ROLES)
    assert sc["status"] == "stopped" and sc["exit_reason"] == "stop"
    assert sc["exit_price"] >= sc["stop_level"] - 1e-9
    assert sc["stop_level"] == pytest.approx(1.5 * sc["entry_price"], abs=1e-4)
    # The put short was never stopped or moved, and is held to settlement.
    assert sp["status"] == "settled"
    assert sp["stop_level"] == pytest.approx(1.5 * sp["entry_price"], abs=1e-4)
    assert lc["status"] == "settled" and lp["status"] == "settled"   # wings never stopped
    assert s["status"] == "settled"
    stop_fills = [f for f in s["fills"] if f["kind"] == "stop"]
    assert len(stop_fills) == 1 and stop_fills[0]["side"] == "BUY"
    stop_pnl = sc["pnl"]
    # 603.5 at the close: the 600 put and both wings settle worthless.
    s = await book_next_morning(runner, clock, monkeypatch)
    await assert_booked(s)
    assert leg(s, "short_call")["status"] == "stopped" and leg(s, "short_call")["pnl"] == stop_pnl
    assert {leg(s, r)["status"] for r in ("short_put", "long_call", "long_put")} == {"settled"}
    assert all(leg(s, r)["exit_price"] == pytest.approx(0.0)
               for r in ("short_put", "long_call", "long_put"))


@pytest.mark.asyncio
async def test_gap_through_stop_fills_at_market():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    gap_at = at(D, 10, 30)
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (4.20, 4.32) if t >= gap_at else None
    s = await make(clock, feed).run_session(D)
    sc = leg(s, "short_call")
    assert sc["status"] == "stopped"
    assert sc["exit_price"] == pytest.approx(4.32)           # one tick, far above stop
    assert sc["exit_price"] > sc["stop_level"] * 1.5
    assert sc["stop_trigger_quote"] == [4.20, 4.32]
    assert datetime.fromisoformat(sc["stop_triggered_at"]) - gap_at < timedelta(seconds=3)
    assert leg(s, "short_put")["status"] == "settled" and s["status"] == "settled"


@pytest.mark.asyncio
async def test_whipsaw_stops_both_shorts_independently(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    up = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    down = ramp(at(D, 11, 0), at(D, 13, 0), 603.5, 596.0)
    path = lambda t: up(t) if t < at(D, 11, 0) else down(t)  # noqa: E731
    runner = make(clock, FakeFeed(clock, path))
    s = await runner.run_session(D)
    sc, sp = leg(s, "short_call"), leg(s, "short_put")
    assert sc["status"] == "stopped" and sp["status"] == "stopped"
    assert sc["exit_time"] < sp["exit_time"]
    assert leg(s, "long_call")["status"] == "settled"
    assert leg(s, "long_put")["status"] == "settled"
    assert s["status"] == "settled"
    # 596 at the close: both wings (610 C, 590 P) settle worthless.
    s = await book_next_morning(runner, clock, monkeypatch)
    await assert_booked(s)
    assert [leg(s, r)["status"] for r in L.ROLES] == ["stopped", "stopped", "settled", "settled"]


@pytest.mark.asyncio
async def test_close_before_settlement_flattens_30_minutes_before_the_close():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.4))
    bid_wings_late(feed)
    s = await make(clock, feed, PRE).run_session(D)
    assert all(l["status"] == "closed" and l["exit_reason"] == "pre_settlement" for l in s["legs"])
    exits = [f for f in s["fills"] if f["kind"] == "pre_settlement"]
    t = datetime.fromisoformat(exits[0]["ts"])
    assert at(D, 15, 30) <= t < at(D, 16, 0)
    # Shorts are bought back first; each wing is sold only once its short is closed.
    assert [(f["role"], f["side"]) for f in exits] == [
        ("short_call", "BUY"), ("short_put", "BUY"), ("long_call", "SELL"), ("long_put", "SELL")]
    assert all(f["order_id"] for f in exits)
    assert s["status"] == "closed" and s["reconciliation"]["ok"], s["reconciliation"]
    assert s["fees"] == pytest.approx(8.0)
    assert s["realized_pnl"] == pytest.approx(sum(l["pnl"] for l in s["legs"]), abs=0.02)


# --- skips / guards ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_no_0dte_expiry_skips():
    clock = SimClock(at(D, 9, 0))
    s = await make(clock, FakeFeed(clock, flat(), has_expiry=False)).run_session(D)
    assert s["status"] == "skipped" and "no 0DTE" in s["reason"]
    assert await trades() == []


@pytest.mark.asyncio
async def test_holiday_does_nothing():
    d = date(2026, 11, 26)
    clock = SimClock(at(d, 9, 0))
    assert await make(clock, FakeFeed(clock, flat())).run_session(d) is None
    assert await store.get_session(KEY, d) is None


@pytest.mark.asyncio
async def test_half_day_skips_when_the_gate_is_set_above_the_time_left():
    """The gate is still a setting: set above 195 min, a half day skips at the signal."""
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    s = await make(clock, FakeFeed(clock, flat()),
                   replace(P, min_minutes_to_close=240)).run_session(d)
    assert s["status"] == "skipped" and "early close" in s["reason"]
    assert clock.now() <= at(d, 9, 46) and "only 195 min" in s["reason"], s["reason"]


def test_half_days_trade_by_default_with_a_1230_cutoff():
    """ADR-0018 (user 2026-12-15): gate 60 min, cutoff min(15:00, close - 30)."""
    from app.config import Settings
    p = IronFlyParams.for_xsp(Settings())
    assert (p.min_minutes_to_close, p.entry_fill_cutoff_before_close) == (60.0, 30.0)
    assert p.entry_fill_cutoff == time(15, 0)
    assert IronFlyParams(entry_fill_cutoff_before_close=-1).validate()
    r = make(SimClock(at(D, 9, 0)), None, p)
    half = date(2026, 11, 27)
    assert r._cutoff_for(half, datetime.combine(half, time(13, 0), tzinfo=ET)) == at(half, 12, 30)
    assert r._cutoff_for(D, datetime.combine(D, time(16, 0), tzinfo=ET)) == at(D, 15, 0)
    r.p = replace(p, entry_fill_cutoff_before_close=90)       # the earlier of the two wins
    assert r._cutoff_for(D, datetime.combine(D, time(16, 0), tzinfo=ET)) == at(D, 14, 30)


@pytest.mark.asyncio
async def test_a_half_day_enters_at_0945_and_settles_off_the_1300_close():
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(d)                 # the defaults: no skip
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(d, 9, 45) <= s["entry_time"] <= at(d, 9, 46)
    assert s["close_time"].astimezone(ET).time() == time(13, 0)
    # Settled from the value read after the 13:00 bell (settlement_delay_seconds later),
    # and booked (the EOD check included) by then, not at 16:01.
    assert feed.settle_reads and at(d, 13, 0) < feed.settle_reads[-1] <= at(d, 13, 2)
    assert s["closed_time"] <= at(d, 13, 5)
    assert s["reconciliation"] is not None


@pytest.mark.asyncio
async def test_a_half_day_data_wait_ends_at_the_1230_cutoff():
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(d, 13, 0))
    s = await make(clock, feed).run_session(d)
    assert s["status"] == "skipped", s["reason"]
    assert "12:30 ET entry cutoff" in s["reason"] and "early close" not in s["reason"]
    assert at(d, 12, 30) <= clock.now() <= at(d, 12, 31)


@pytest.mark.asyncio
async def test_a_half_day_data_wait_that_clears_by_1215_still_enters():
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(d, 12, 15))
    s = await make(clock, feed).run_session(d)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(d, 12, 15) <= s["entry_time"] <= at(d, 12, 16)


@pytest.mark.asyncio
async def test_stale_spot_past_grace_waits_and_enters_once_clean():
    """User 2026-12-15 ("Wait until cutoff"): bad data at the signal never skips after
    the grace window; it is re-checked every second and the fly enters once clean."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 12, 0))
    alerts = []
    s = await make(clock, feed, alerts=alerts).run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(D, 12, 0) <= s["entry_time"] <= at(D, 12, 1)
    waits = [m for k, m in alerts if k.endswith("_entry_wait")]
    assert len(waits) == 1 and "still waiting for clean data" in waits[0]


@pytest.mark.asyncio
async def test_an_unreadable_fund_snapshot_still_skips_at_the_end_of_grace():
    """The one signal-time miss the user kept as a skip: no fund snapshot (equity
    unavailable) ends the day at the grace window, with the fund alert."""
    clock = SimClock(at(D, 9, 0))
    alerts = []
    r = make(clock, FakeFeed(clock, flat()), alerts=alerts)

    async def no_fund(d):
        return None
    r.fund_fn = no_fund
    s = await r.run_session(D)
    assert s["status"] == "skipped" and "entry window closed" in s["reason"], s["reason"]
    assert clock.now() <= at(D, 9, 48)
    assert [k for k, _ in alerts if k.endswith("_fund")]


@pytest.mark.asyncio
async def test_a_data_wait_clearing_at_1400_enters_and_does_not_trip_the_240_guard():
    """min_minutes_to_close is measured at the signal: a wait that clears at 14:00 (120
    min before the close, under a 240-min gate) still enters on a normal day."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 14, 0))
    s = await make(clock, feed, replace(P, min_minutes_to_close=240)).run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(D, 14, 0) <= s["entry_time"] <= at(D, 14, 1)


@pytest.mark.asyncio
async def test_stale_spot_all_day_ends_unfilled_at_the_entry_cutoff():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 16, 0))
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "skipped"
    assert "15:00 ET entry cutoff" in s["reason"] and "stale" in s["reason"], s["reason"]
    assert "early close" not in s["reason"]


@pytest.mark.asyncio
async def test_briefly_stale_spot_enters_within_grace():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 9, 45, 30))
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4
    assert at(D, 9, 45, 30) <= s["entry_time"] <= at(D, 9, 47)


@pytest.mark.asyncio
async def test_wide_leg_spread_all_day_ends_unfilled_at_the_cutoff():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    feed.overrides[feed.sym(D, "P", 590)] = lambda t: (0.05, 0.40)
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "skipped" and "max_leg_spread" in s["reason"]
    assert "15:00 ET entry cutoff" in s["reason"]           # waited, never skipped early


@pytest.mark.asyncio
async def test_equity_below_one_fly_max_loss_skips():
    clock = SimClock(at(D, 9, 0))
    s = await make(clock, FakeFeed(clock, flat()), equity=100).run_session(D)
    assert s["status"] == "skipped" and "sizing" in s["reason"]


@pytest.mark.asyncio
async def test_late_start_records_missed():
    clock = SimClock(at(D, 13, 0))
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "missed"
    assert await trades() == []


@pytest.mark.asyncio
async def test_strategy_halt_blocks_entry():
    clock = SimClock(at(D, 9, 0))
    await store.set_halt("unverified fill", key=KEY)
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "skipped" and "unverified fill" in s["reason"]
    assert not entry_fills(s)


# --- idempotency / restart / kill --------------------------------------------------
@pytest.mark.asyncio
async def test_never_double_enters_a_day():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat())
    s1 = await make(clock, feed).run_session(D)
    clock.t = at(D, 9, 30)                                  # same day, re-run
    s2 = await make(clock, feed).run_session(D)
    assert s2["id"] == s1["id"] and s2["status"] == "settled"
    assert len(entry_fills(s2)) == 4 and len(await trades()) == 4


async def _run_until(runner_coro, clock, until: datetime):
    task = asyncio.ensure_future(runner_coro)
    while clock.now() < until and not task.done():
        await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_restart_mid_position_recovers_legs_and_stops(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 13, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open"
    stops_before = {l["role"]: l.get("stop_level") for l in mid["legs"]}
    # New process: fresh runner, feed and executor; same DB.
    feed2 = FakeFeed(clock, path)
    await feed2.contracts("XSP", D)                         # symbol table for the fake
    runner = make(clock, feed2)
    s = await runner.run_session(D)
    assert s["id"] == mid["id"]
    assert len(entry_fills(s)) == 4                         # no second entry
    assert {l["role"]: l.get("stop_level") for l in s["legs"]} == stops_before
    assert leg(s, "short_call")["status"] == "stopped"      # stop still enforced
    assert s["status"] == "settled"
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))


@pytest.mark.asyncio
async def test_crash_during_entry_does_not_reenter():
    clock = SimClock(at(D, 10, 0))
    await store.create_session(KEY, D, status="entering", mode="alpaca_paper",
                               close_time=at(D, 16, 0))
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "failed" and "interrupted during entry" in s["reason"]
    assert await trades() == []


@pytest.mark.asyncio
async def test_kill_switch_mid_position_stops_management():
    from app.engine.worker import close_open_trades
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat())
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 11, 0))
    assert await close_open_trades() >= 4                   # what the kill route does
    assert all(t.status == "closed" for t in await trades())
    feed2 = FakeFeed(clock, flat())
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2).run_session(D)
    assert s["status"] == "killed"
    assert all(l["status"] == "abandoned" for l in s["legs"])
    assert len(entry_fills(s)) == 4


# --- circuit breaker ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_daily_loss_breach_halts_until_cleared(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (14.8, 15.0) if t >= at(D, 10) else None
    alerts = []
    runner = make(clock, feed, alerts=alerts)
    s = await runner.run_session(D)
    assert s["daily_loss_breached"] is True
    assert leg(s, "short_put")["status"] == "settled"       # no flatten by default
    assert any(k == "xsp_fly_daily_loss" for k, _ in alerts)
    assert "max_daily_loss" in (await store.halt_reason(key=KEY))
    d2 = D + timedelta(days=1)
    clock.t = at(d2, 9, 0)
    s2 = await make(clock, FakeFeed(clock, flat())).run_session(d2)
    assert s2["status"] == "skipped" and "halted" in s2["reason"]
    assert await store.clear_halt(key=KEY) is True
    # The breach day's surviving legs settled at its close.
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))
    d3 = D + timedelta(days=2)
    clock.t = at(d3, 9, 0)
    s3 = await make(clock, FakeFeed(clock, flat())).run_session(d3)
    assert s3["status"] == "settled" and len(entry_fills(s3)) == 4


@pytest.mark.asyncio
async def test_daily_loss_breach_can_flatten():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (14.8, 15.0) if t >= at(D, 10) else None
    s = await make(clock, feed, replace(P, flatten_on_daily_loss=True)).run_session(D)
    assert leg(s, "short_put")["exit_reason"] == "daily_loss"
    assert leg(s, "long_call")["exit_reason"] == "daily_loss"
    assert leg(s, "long_put")["exit_reason"] == "daily_loss"
    exit_at = datetime.fromisoformat(leg(s, "short_put")["exit_time"])
    assert exit_at < at(D, 10, 5)                            # flattened on the breach
    assert s["status"] == "closed" and s["reconciliation"]["ok"], s["reconciliation"]


# --- execution paths ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_combo_partial_fills_accumulate_to_target(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    params = replace(P, entry_price_basis="mid")        # the ladder this test walks
    runner = make(clock, feed, params, equity=6_000,
                  executor=TestExec(feed, clock, max_fill_qty=1))
    s = await runner.run_session(D)
    assert s["contracts"] == 2 and all(l["qty"] == 2 for l in s["legs"])
    assert len(entry_fills(s)) == 8
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))


@pytest.mark.asyncio
async def test_leg_in_buys_wings_before_body(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    runner = make(clock, feed, executor=TestExec(feed, clock, supports_combo=False))
    s = await runner.run_session(D)
    order = [(f["role"], f["side"]) for f in entry_fills(s)]
    assert order[:2] == [("long_call", "BUY"), ("long_put", "BUY")]
    assert set(order[2:]) == {("short_call", "SELL"), ("short_put", "SELL")}
    assert s["status"] == "settled"
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))


class _NoPutBody(TestExec):
    """The short put never fills: the leg-in tries to complete it (fresh mid x5, then
    marketable for 60 s), then unwinds everything else and halts with an alert."""

    async def single(self, leg, side, qty, limit, **kw):
        if leg["role"] == "short_put" and side == "SELL":
            return OrderResult("unfilled", detail="no fill")
        return await super().single(leg, side, qty, limit, **kw)


@pytest.mark.asyncio
async def test_leg_in_unwinds_cleanly_when_body_does_not_fill():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat())
    alerts = []
    s = await make(clock, feed, executor=_NoPutBody(feed, clock, supports_combo=False),
                   alerts=alerts).run_session(D)
    assert s["status"] == "error" and "could not be completed" in s["reason"], s["reason"]
    assert any("error" in k for k, _ in alerts)
    net: dict[str, int] = {}
    for f in s["fills"]:
        net[f["symbol"]] = net.get(f["symbol"], 0) + (-1 if f["side"] == "SELL" else 1) * f["qty"]
    assert set(net.values()) == {0}                          # flat in every symbol
    kinds = [(f["role"], f["kind"]) for f in s["fills"] if f["kind"] != "entry"]
    # Excess short body is bought back BEFORE the wings are sold.
    assert kinds[0] == ("short_call", "unwind")
    assert {r for r, _ in kinds[1:]} == {"long_call", "long_put"}
    assert await trades() == []


# --- several sessions --------------------------------------------------------------
@pytest.mark.asyncio
async def test_multi_session_paper_week_over_thanksgiving(monkeypatch):
    """run_forever across Mon 11/23 .. Mon 11/30: three regular days, Thanksgiving
    (closed), the 13:00 half day (traded since ADR-0018), then Monday. Each day's
    surviving legs cash-settle at that day's close."""
    start = at(date(2026, 11, 23), 7, 0)
    paths = {
        date(2026, 11, 23): flat(600.0),
        date(2026, 11, 24): ramp(at(date(2026, 11, 24), 10), at(date(2026, 11, 24), 11),
                                 605.0, 609.0),
        date(2026, 11, 25): flat(598.0),
        date(2026, 11, 27): flat(601.0),
        date(2026, 11, 30): ramp(at(date(2026, 11, 30), 12), at(date(2026, 11, 30), 15),
                                 600.0, 594.0),
    }
    clock = SimClock(start)
    feed = FakeFeed(clock, lambda t: paths.get(t.date(), flat(600.0))(t))
    runner = make(clock, feed)
    await _run_until(runner.run_forever(), clock, at(date(2026, 12, 1), 8, 30))
    rows = {s["session_date"]: s for s in await store.recent_sessions(KEY, 20)}
    assert sorted(rows) == [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25),
                            date(2026, 11, 27), date(2026, 11, 30)]
    assert date(2026, 11, 26) not in rows
    for d in (date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27),
              date(2026, 11, 30)):
        assert rows[d]["status"] == "settled", (d, rows[d]["reason"])
        assert rows[d]["settlement_price"] is not None
        assert rows[d]["close_time"].astimezone(ET).time() == (
            time(13, 0) if d == date(2026, 11, 27) else time(16, 0))
        assert rows[d]["realized_pnl"] == pytest.approx(
            L.option_premium_cash(rows[d]["fills"]) - rows[d]["fees"], abs=0.01)
    assert leg(rows[date(2026, 11, 24)], "short_call")["status"] == "stopped"
    assert leg(rows[date(2026, 11, 30)], "short_put")["status"] == "stopped"
    trs = await trades()
    assert len(trs) == 20 and all(t.status == "closed" for t in trs)
    assert sum(t.pnl for t in trs) == pytest.approx(
        sum(rows[d]["realized_pnl"] for d in rows if rows[d]["realized_pnl"] is not None),
        abs=0.05)


# --- wiring ------------------------------------------------------------------------
@pytest.mark.usefixtures("armed")
def test_registered_alpaca_only_and_refused_live(monkeypatch):
    from app.config import get_settings
    from app.strategies import registry
    from app.strategies.iron_fly import XspIronFlyStrategy
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(st, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(st, "enable_live_orders", True)
    assert registry.get_strategy("spy_iron_fly") is None   # SPY removed (ADR-0013)
    s = registry.get_strategy("xsp_iron_fly")
    assert isinstance(s, XspIronFlyStrategy) and s.ready and not s.external_runner
    assert IronFlyParams().mode == "alpaca_paper"
    # The routing and live-refusal gate.
    assert XspIronFlyStrategy(IronFlyParams(ticker="XSP")).activation_block_reason() is None
    assert IronFlyParams(mode="sim").validate()            # there is no simulated mode
    reason = XspIronFlyStrategy(IronFlyParams(ticker="XSP", mode="live")).activation_block_reason()
    assert reason and "never sends orders to Tastytrade" in reason


@pytest.mark.asyncio
async def test_worker_dispatches_run_live_first():
    from app.engine.worker import run_strategy
    from app.strategies.base import BaseStrategy

    class S(BaseStrategy):
        key = "x"
        ran = False

        async def scan(self, universe):
            raise AssertionError("generic loop must not run")

        async def run_live(self):
            S.ran = True

    await run_strategy(S())
    assert S.ran


def test_reconcile_flags_open_leg_and_unflat_ledger():
    s = {"mode": "sim", "fees": 0.0, "legs": [
        {"role": "short_call", "qty": 1, "status": "open", "trade_id": 1, "pnl": 0}],
        "fills": [{"symbol": "X", "side": "SELL", "qty": 1, "fee": 0}]}
    rec = reconcile_session(s, {1: {"status": "open", "pnl": None}})
    assert not rec["ok"] and len(rec["issues"]) == 3
    assert rec["scope"].startswith("internal")


# --- review fixes: stuck stop closes, stale quotes, interrupted entries, kill view ----
class _StuckCallStop(TestExec):
    """Nobody sells the short call back: its stop close can never fill."""

    async def single(self, leg, side, qty, limit, **kw):
        if leg["role"] == "short_call" and side == "BUY":
            return OrderResult("unfilled", detail="no liquidity")
        return await super().single(leg, side, qty, limit, **kw)


@pytest.mark.asyncio
async def test_unfilled_stop_close_does_not_blind_the_other_short(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, lambda t: 600.0 if t < at(D, 11) else ramp(
        at(D, 11), at(D, 13), 600.0, 596.0)(t))
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (4.20, 4.32) if t >= at(D, 10, 30) else None
    runner = make(clock, feed, executor=_StuckCallStop(feed, clock))
    s = await runner.run_session(D)
    sc, sp = leg(s, "short_call"), leg(s, "short_put")
    # The call's stop fired but never filled: it stayed on into the bell and then
    # cash-settled at intrinsic (no closing order ever filled)...
    assert sc["stop_triggered_at"] is not None
    assert sc["status"] == "settled" and sc["exit_reason"] == "settlement"
    assert not sc.get("order_exit_qty")
    # ...while the put's stop was still watched and fired on the afternoon slide.
    assert sp["status"] == "stopped"
    assert datetime.fromisoformat(sp["exit_time"]) < at(D, 13, 30)
    assert s["status"] == "settled"
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))


@pytest.mark.asyncio
async def test_executor_does_not_send_an_order_on_a_stale_quote():
    clock = SimClock(at(D, 10, 0))
    feed = FakeFeed(clock, flat())
    await feed.contracts("XSP", D)
    sym = feed.sym(D, "C", 600)
    feed.overrides[sym] = lambda t: (1.00, 1.04, at(D, 9, 59, 20))     # 40 s old
    ex = TestExec(feed, clock)
    one = {"role": "short_call", "symbol": sym, "action": "SELL",
           "occ": occ_for(D, "C", 600)}
    res = await ex.single(one, "BUY", 1, 1.10, max_age=30.0)
    assert res.status == "unfilled" and "stale" in res.detail
    res = await ex.combo([one], 1, 0.5, max_age=30.0)
    assert res.status == "unfilled" and "stale" in res.detail
    assert ex.port.bodies == []                                         # nothing sent
    assert (await ex.single(one, "BUY", 1, 1.10, max_age=60.0)).filled_qty == 1


@pytest.mark.asyncio
async def test_flatten_does_not_book_a_frozen_quote():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.4))
    bid_wings_late(feed)
    frozen = at(D, 15, 20)
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (0.30, 0.34, frozen) if t >= frozen else None
    s = await make(clock, feed, PRE).run_session(D)
    sc, sp, lc, lp = (leg(s, r) for r in L.ROLES)
    assert sp["exit_reason"] == "pre_settlement"              # fresh quote: flattened
    assert lp["exit_reason"] == "pre_settlement"
    # Frozen quote: no close order is priced off it, and the call wing stays on as
    # the short's protection.
    assert not [f for f in s["fills"] if f["role"] in ("short_call", "long_call")
                and f["kind"] not in ("entry", "settle")]
    # They are held to the bell and cash-settle at intrinsic, never booked off the
    # frozen quote.
    assert sc["status"] == "settled" and lc["status"] == "settled"
    assert s["status"] == "settled" and s["settlement_price"] == pytest.approx(600.4)
    assert s["realized_pnl"] is not None and await store.halt_reason(key=KEY) is None


class _HangAfterFirstFill(TestExec):
    """Fills one combo then never answers again: a process killed mid-entry."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.combos = 0
        self.hung = asyncio.Event()

    async def _hang(self):
        self.hung.set()
        await asyncio.Event().wait()

    async def combo(self, legs, qty, limit_credit, **kw):
        if self.combos:
            await self._hang()
        res = await super().combo(legs, 1, limit_credit, **kw)
        self.combos += res.filled_qty
        return res

    # The entry now rests one combo and reads it (place / wait / finish): once a read has
    # shown a fill, the next call never answers.
    async def place(self, body, intent, qty, **kw):
        if body.get("order_class") == "mleg" and self.combos:
            await self._hang()
        return await super().place(body, intent, qty, **kw)

    async def wait(self, order_id, window):
        if self.combos:
            await self._hang()
        o = await super().wait(order_id, window)
        if o and int(o.get("filled_qty") or 0):
            self.combos += int(o["filled_qty"])
        return o

    async def single(self, leg, side, qty, limit, **kw):
        if side == "SELL" and leg["action"] == "SELL":   # the body: hang before it fills
            await self._hang()
        return await super().single(leg, side, qty, limit, **kw)


TWO = replace(P, max_daily_loss_per_contract=2500, entry_reprice_seconds=1.0)


async def _interrupted_entry(clock, *, combo=True):
    feed = FakeFeed(clock, flat(600.0))
    ex = _HangAfterFirstFill(feed, clock, supports_combo=combo, max_fill_qty=1)
    task = asyncio.ensure_future(
        make(clock, feed, TWO, equity=6_000, executor=ex).run_session(D))
    await asyncio.wait_for(ex.hung.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    s = await store.get_session(KEY, D)
    assert s["status"] == "entering"
    return s


@pytest.mark.asyncio
async def test_restart_mid_combo_entry_manages_the_filled_fly(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    s0 = await _interrupted_entry(clock)
    assert [l["qty"] for l in s0["legs"]] == [1, 1, 1, 1]
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    runner = make(clock, feed2, TWO, equity=6_000)
    s = await runner.run_session(D)
    assert s["id"] == s0["id"] and len(entry_fills(s)) == 4   # resumed, never re-entered
    assert s["contracts"] == 1 and s["net_credit"] > 0
    assert all(l["stop_level"] for l in s["legs"] if l["action"] == "SELL")
    assert s["status"] == "settled"
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))
    assert len(await trades()) == 4


@pytest.mark.asyncio
async def test_restart_mid_leg_in_unwinds_unmatched_wings():
    clock = SimClock(at(D, 9, 0))
    s0 = await _interrupted_entry(clock, combo=False)
    assert {l["role"]: l["qty"] for l in s0["legs"]} == {
        "short_call": 0, "short_put": 0, "long_call": 2, "long_put": 2}
    feed2 = FakeFeed(clock, flat(600.0), needs_subscribe=True)   # fresh process: empty cache
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, TWO, equity=6_000).run_session(D)
    assert s["status"] == "failed" and "unmatched fills unwound" in s["reason"]
    net: dict[str, int] = {}
    for f in s["fills"]:
        net[f["symbol"]] = net.get(f["symbol"], 0) + (-1 if f["side"] == "SELL" else 1) * f["qty"]
    assert set(net.values()) == {0} and await trades() == []


@pytest.mark.asyncio
async def test_restart_mid_leg_in_after_an_alpaca_lowered_close_unwinds_nothing():
    """#238 review nit 1, the resume gate: the same interrupted leg-in (wings 2/2, no
    body), but Alpaca lowered the close to 13:00 and the restart is at 14:00. The stored
    close is still 16:00; no unwind may be sent past the real close. The filled wings go
    to settlement as they are."""
    from app.services import trading_calendar as tc
    clock = SimClock(at(D, 9, 0))
    s0 = await _interrupted_entry(clock, combo=False)
    assert s0["close_time"] == at(D, 16, 0)
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    tc.set_alpaca_override(D, at(D, 13, 0))     # conftest clears overrides after each test
    clock.t = at(D, 14, 0)
    s = await make(clock, feed2, TWO, equity=6_000).run_session(D)
    assert [f for f in s["fills"] if f["kind"] != "settle"] == s0["fills"]
    assert {l["role"]: l["qty"] for l in s["legs"]} == {
        "short_call": 0, "short_put": 0, "long_call": 2, "long_put": 2}
    assert s["status"] == "settled" and s["close_time"] == at(D, 13, 0)


@pytest.mark.asyncio
async def test_entry_skip_reason_names_stale_option_quotes():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat())
    feed.overrides[feed.sym(D, "P", 590)] = lambda t: (0.10, 0.12, t - timedelta(seconds=20))
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "skipped" and "stale quote" in s["reason"], s["reason"]


@pytest.mark.asyncio
async def test_entry_interrupted_on_a_prior_day_is_settled_on_the_next_start(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    s0 = await _interrupted_entry(clock)
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await book_next_morning(make(clock, feed2, TWO, equity=6_000), clock, monkeypatch)
    # Booked from its own entry fills plus the settlement at intrinsic (no new orders).
    assert [f for f in s["fills"] if f["kind"] != "settle"] == s0["fills"]
    await assert_booked(s)
    assert len(await trades()) == 4             # resumed, activated, then cash-settled


@pytest.mark.asyncio
async def test_status_view_shows_killed_right_after_the_kill_switch():
    from app.engine.worker import close_open_trades
    from app.strategies.iron_fly import XspIronFlyStrategy
    clock = SimClock(at(D, 9, 0))
    await _run_until(make(clock, FakeFeed(clock, flat())).run_session(D), clock, at(D, 11))
    view = await XspIronFlyStrategy(IronFlyParams()).status_view()
    assert view["sessions"][0]["status"] == "open"
    await close_open_trades()
    view = await XspIronFlyStrategy(IronFlyParams()).status_view()
    assert view["sessions"][0]["status"] == "killed"


@pytest.mark.asyncio
async def test_leg_fees_come_from_the_booked_fills_when_the_rate_changes_mid_session():
    """2026-12-09: the entry was booked at $1.00 a contract, a restart switched to $0.61,
    then a stop filled. Each leg's fees are what its fills were charged, so the legs
    (TradeRecords, journal) add up to the session's fees and P&L."""
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 13, 0), 600.0, 603.5)
    await _run_until(make(clock, FakeFeed(clock, path)).run_session(D), clock, at(D, 11, 0))
    assert (await store.get_session(KEY, D))["status"] == "open"
    feed2 = FakeFeed(clock, path)
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, replace(P, fees_per_contract=0.61)).run_session(D)
    assert s["status"] == "settled"
    q = s["contracts"]
    sc = leg(s, "short_call")
    assert sc["status"] == "stopped"
    assert {f["fee"] for f in entry_fills(s)} == {1.0 * q}                 # old rate
    stop = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["fee"] for f in stop) == pytest.approx(0.61 * q)          # new rate
    assert sc["fees"] == pytest.approx(1.0 * q + 0.61 * q)
    assert sum(float(l["fees"]) for l in s["legs"]) == pytest.approx(s["fees"])
    trs = await trades()
    assert sum(t.pnl for t in trs) == pytest.approx(s["realized_pnl"], abs=0.02)


class _HangAfterThreeBodyFills(_HangAfterFirstFill):
    """Legged entry for 2 flies, killed mid-body: both wings fill 2, then the body fills
    3 contracts in all (short call 2, short put 1) before the process stops answering."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.body = 0

    async def single(self, leg, side, qty, limit, **kw):
        if side == "SELL" and leg["action"] == "SELL":
            if self.body >= 3:
                await self._hang()
            res = await TestExec.single(self, leg, side, qty, limit, **kw)
            self.body += res.filled_qty
            return res
        return await TestExec.single(self, leg, side, qty, limit, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_rate", [1.0, 0.61], ids=["same_rate", "rate_change"])
async def test_excess_unwound_on_restart_keeps_its_fees_out_of_the_legs(restart_rate):
    """A restart pairs an interrupted legged entry (wings 2/2, body 2/1): it unwinds the
    excess (1 of each wing, 1 short call) and trades 1 fly. Each leg's fees are its
    entry-fill fee per contract x 1 plus its own closing fills; the unwind's fees, and the
    unwound contracts' entry fees, stay in the session's other fees, at any rate."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    ex = _HangAfterThreeBodyFills(feed, clock, supports_combo=False, max_fill_qty=1)
    task = asyncio.ensure_future(
        make(clock, feed, TWO, equity=6_000, executor=ex).run_session(D))
    await asyncio.wait_for(ex.hung.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    s0 = await store.get_session(KEY, D)
    assert {l["role"]: l["qty"] for l in s0["legs"]} == {
        "short_call": 2, "short_put": 1, "long_call": 2, "long_put": 2}
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, replace(TWO, fees_per_contract=restart_rate),
                   equity=6_000).run_session(D)
    assert s["status"] == "settled" and s["contracts"] == 1
    assert all(int(l["qty"]) == 1 for l in s["legs"])
    unwinds = [f for f in s["fills"] if f["kind"] == "unwind"]
    assert sorted(f["role"] for f in unwinds) == ["long_call", "long_put", "short_call"]
    assert all(f["fee"] == pytest.approx(restart_rate * f["qty"]) for f in unwinds)
    excess_entry = 0.0
    for l in s["legs"]:
        role = l["role"]
        entry = [f for f in s["fills"] if f["role"] == role and f["kind"] == "entry"]
        per = sum(f["fee"] for f in entry) / sum(f["qty"] for f in entry)
        assert per == pytest.approx(1.0)                    # the entry ran at $1.00
        closing = sum(f["fee"] for f in s["fills"] if f["role"] == role
                      and f["kind"] not in ("entry", "unwind", "settle", "abandon"))
        assert l["fees"] == pytest.approx(per * 1 + closing)
        excess_entry += per * (sum(f["qty"] for f in entry) - 1)
    legs_fees = sum(float(l["fees"]) for l in s["legs"])
    assert legs_fees + sum(f["fee"] for f in unwinds) + excess_entry == pytest.approx(s["fees"])
    trs = await trades()
    other = float(s["fees"]) - legs_fees
    assert s["realized_pnl"] == pytest.approx(
        sum(t.pnl for t in trs) + float(s["extra_pnl"]) - other, abs=0.02)


@pytest.mark.asyncio
async def test_a_transient_error_during_the_wait_is_retried_not_missed():
    """CODE REVIEWER #136 S1: an exception in a wait read (here the subscribe) is one more
    bad read, retried next second; the day still enters once clean."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    real = feed.subscribe

    async def flaky(symbols):
        if at(D, 10, 0) <= clock.now() < at(D, 10, 0, 5):
            raise ConnectionError("streamer reset")
        return await real(symbols)
    feed.subscribe = flaky
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(D, 11, 0) <= s["entry_time"] <= at(D, 11, 1)


@pytest.mark.asyncio
async def test_a_fund_read_after_a_long_data_wait_gets_its_own_grace():
    """The fund snapshot is read only once the quotes are clean. After a data wait that
    clears at 11:00, one failed fund read is retried for the grace, not skipped at once."""
    clock = SimClock(at(D, 9, 0))
    r = make(clock, FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0)))

    async def fund(d):
        if clock.now() < at(D, 11, 0, 30):
            return None                                        # unreadable for 30 s
        return await real(d)

    async def real(d):
        from types import SimpleNamespace
        return SimpleNamespace(fund=5000.0, position=1, equity=100000.0, percent=5.0,
                               snapshot_date=D)
    r.fund_fn = fund
    s = await r.run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(D, 11, 0, 30) <= s["entry_time"] <= at(D, 11, 2)


# --- a restart resumes the 09:45 wait (user 2026-12-15, like QQQ's entry_waiting) ------
@pytest.mark.asyncio
async def test_a_crash_mid_wait_resumes_and_enters_once_the_data_is_clean():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "waiting", mid                    # saved before any order
    w = mid["reconciliation"]["entry_waiting"]
    assert w["kind"] == "data" and "stale" in w["why"]
    assert at(D, 9, 45) <= datetime.fromisoformat(w["since"]) <= at(D, 9, 46)
    clock.t = at(D, 10, 30)                                    # a fresh runner, late
    feed2 = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    s = await make(clock, feed2).run_session(D)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s["reason"]
    assert at(D, 11, 0) <= s["entry_time"] <= at(D, 11, 1)    # not "missed"
    assert s["reconciliation"]["entry_waiting"]["cleared"]


@pytest.mark.asyncio
async def test_a_wait_resumed_after_the_cutoff_ends_unfilled():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    clock.t = at(D, 15, 10)
    alerts = []
    s = await make(clock, FakeFeed(clock, flat()), alerts=alerts).run_session(D)
    assert s["status"] == "skipped", s
    assert "15:00 ET entry cutoff" in s["reason"] and "resumed after the cutoff" in s["reason"]
    assert [k for k, _ in alerts if k.endswith("_entry_wait")]
    assert not entry_fills(s)


@pytest.mark.asyncio
async def test_a_late_runner_with_no_saved_wait_is_still_missed():
    clock = SimClock(at(D, 10, 30))
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "missed"


@pytest.mark.asyncio
async def test_a_wait_left_from_an_earlier_day_is_closed_as_skipped():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 16, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    nxt = D + timedelta(days=1)
    clock.t = at(nxt, 8, 0)
    await make(clock, FakeFeed(clock, flat())).recover_stale(nxt)
    old = await store.get_session(KEY, D)
    assert old["status"] == "skipped" and "before it resumed" in old["reason"]
    assert not await store.has_unfinished(KEY)


@pytest.mark.asyncio
async def test_a_wait_does_not_count_as_open_exposure():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 16, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    assert (await store.get_session(KEY, D))["status"] == "waiting"
    assert not await store.has_unfinished(KEY)
    assert [x["status"] for x in await store.unfinished_before(KEY, D + timedelta(days=1))] \
        == ["waiting"]


@pytest.mark.asyncio
async def test_a_halt_during_a_wait_ends_the_day_and_a_resumed_runner_never_enters():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    await store.set_halt("daily loss limit", key=KEY)
    clock.t = at(D, 10, 30)
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "skipped" and "halted" in s["reason"], s
    assert not entry_fills(s)


@pytest.mark.asyncio
async def test_a_pause_during_a_live_wait_closes_the_day_with_no_order():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 16, 0))
    r = make(clock, feed)

    async def paused():
        return clock.now() >= at(D, 10, 0)
    r.entries_paused_fn = paused
    s = await r.run_session(D)
    assert s["status"] == "skipped" and "paused during the entry wait" in s["reason"], s
    assert at(D, 10, 0) <= clock.now() <= at(D, 10, 1) and not entry_fills(s)


@pytest.mark.asyncio
async def test_a_user_pause_mid_wait_closes_it_so_a_later_restart_never_enters():
    """CODE REVIEWER #139 S1: Pause/Stop cancels the worker (the wait loop's own check
    never runs); strategy_controls.pause closes the waiting row, so re-activating later
    the same day finds a skipped day, not a wait to resume."""
    from app.db.models import StrategyState
    from app.services import strategy_controls
    from app.strategies.registry import get_strategy
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    assert (await store.get_session(KEY, D))["status"] == "waiting"
    async with session_scope() as db:
        await db.merge(StrategyState(key=KEY, name="XSP", status="scanning"))
    await strategy_controls.pause(get_strategy(KEY))
    row = await store.get_session(KEY, D)
    assert row["status"] == "skipped" and "paused or stopped during the entry wait" in row["reason"]
    clock.t = at(D, 13, 30)                                    # re-activated later
    s = await make(clock, FakeFeed(clock, flat())).run_session(D)
    assert s["status"] == "skipped" and not entry_fills(s)


@pytest.mark.asyncio
async def test_the_kill_switch_closes_a_pending_entry_wait():
    import inspect
    from app.routers import dashboard
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    await _run_until(make(clock, feed).run_session(D), clock, at(D, 10, 0))
    await dashboard._end_entry_waits()
    row = await store.get_session(KEY, D)
    assert row["status"] == "skipped" and "kill switch" in row["reason"]
    assert "await _end_entry_waits()" in inspect.getsource(dashboard.kill_switch)


@pytest.mark.asyncio
async def test_a_waiting_row_changed_by_another_writer_is_never_entered_on():
    """The waiting -> entering claim is a compare-and-swap: if the row was closed while
    the runner waited (here at 10:30), the clean book at 11:00 sends nothing."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    real = feed.subscribe
    done = []

    async def sub(symbols):
        if clock.now() >= at(D, 10, 30) and not done:
            done.append(1)
            await store.close_waiting(KEY, "closed by another writer")
        return await real(symbols)
    feed.subscribe = sub
    s = await make(clock, feed).run_session(D)
    assert s["status"] == "skipped" and "another writer" in s["reason"], s
    assert not entry_fills(s)


@pytest.mark.asyncio
async def test_a_pause_on_the_managed_exit_early_return_ends_a_running_wait(monkeypatch):
    """#141's pause(): iron_fly is managed_exit; with its worker RUNNING and an
    unfinished session (here an earlier day's open fly) pause() takes the early return
    and calls end_entry_wait while the worker still runs. The waiting row is closed, and
    the still-running wait, once the data is clean at 11:00, loses the waiting->entering
    compare-and-swap and sends nothing. (This runner has no pause signal of its own, so
    only the hook can stop it.)"""
    from app.db.models import StrategyState
    from app.engine.manager import engine_manager
    from app.services import strategy_controls
    from app.strategies.registry import get_strategy
    prev = D - timedelta(days=1)
    await store.create_session(KEY, prev, status="open", mode="sim", ticker="XSP",
                               legs=[], fills=[])
    async with session_scope() as db:
        await db.merge(StrategyState(key=KEY, name="XSP", status="scanning"))
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(D, 11, 0))
    task = asyncio.ensure_future(make(clock, feed).run_session(D))
    while clock.now() < at(D, 10, 0) and not task.done():
        await asyncio.sleep(0)
    assert (await store.get_session(KEY, D))["status"] == "waiting"
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key == KEY)
    res = await strategy_controls.pause(get_strategy(KEY))
    assert res["status"] == "exiting" and res["was_running"] is True    # the early return
    assert (await store.get_session(KEY, D))["status"] == "skipped"
    s = await task                                             # the worker carries on...
    assert s["status"] == "skipped" and not entry_fills(s)     # ...and never enters
    assert clock.now() >= at(D, 11, 0)
