"""XSP iron fly (cash-settled) on simulated time: the SPY sim harness
(tests/test_iron_fly_sim.py: SimClock, Black-Scholes FakeFeed) with XSP symbols and a
scripted settlement value, and the real AlpacaFlyExecutor on a fake Alpaca
(tests/fly_fakes.py). Covers what differs from SPY: surviving legs settle at intrinsic
against the 4:00 pm settlement value (never broker expiry evidence), an unsettled day
settles on a later start, an unbid long wing is abandoned at 0, plus XSP ticks and
fund sizing. No network.

Restored and adapted from the pre-#26 tests/test_xsp_fly_sim.py.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_xsp.db ../.venv/bin/python -m pytest tests/test_xsp_fly_sim.py
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.db.base import init_db, session_scope
from app.db.models import IronFlySession, SystemFlag, TradeRecord
from app.services import fund_allocation as fa
from app.strategies.iron_fly import calendar as cal
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.feed import Contract
from app.strategies.iron_fly.params import IronFlyParams
from app.strategies.iron_fly.runner import IronFlyRunner
from tests import fly_fakes
from tests.fly_fakes import TestExec, occ_for
from tests.test_iron_fly_sim import (FakeFeed, SimClock, _NoPutBody, _run_until,
                                     _StuckCallStop, at, flat, ramp)

KEY = "xsp_iron_fly"
D = date(2026, 11, 23)                      # a Monday, regular session
P = IronFlyParams(ticker="XSP", monitor_interval=2.0, fees_per_contract=1.0,
                  entry_mid_tries=1, entry_reprice_step=0.05, max_entry_concession=0.10)


class XspFeed(FakeFeed):
    """The SPY sim feed with XSP streamer/OCC symbols and a scripted cash settlement
    value: ``path(close)`` once the close has passed, None while ``settle_none``."""

    root = "XSP"                             # the fake Alpaca resolves XSP OCC symbols

    def __init__(self, clock, path, *, settle_none=False, **kw) -> None:
        super().__init__(clock, path, **kw)
        self.settle_none = settle_none
        self.settle_reads: list[datetime] = []

    def sym(self, d: date, right: str, k: float) -> str:
        return f".XSP{d:%y%m%d}{right}{k:g}"

    async def contracts(self, ticker, expiry):
        assert ticker == "XSP"
        if not self.has_expiry:
            return []
        s0 = round(self.path(at(expiry, 9, 45)))
        out = []
        for k in range(s0 - 40, s0 + 41):
            for r in ("C", "P"):
                sym = self.sym(expiry, r, k)
                self.meta[sym] = (r, float(k), expiry)
                out.append(Contract(r, float(k), sym, occ_for(expiry, r, k, "XSP")))
        return out

    async def settlement_price(self, ticker, d, close_dt, now):
        assert ticker == "XSP"
        self.settle_reads.append(now)
        if self.settle_none or now < close_dt:
            return None
        return self.path(close_dt)


def make(clock, feed, params=P, *, equity=5000.0, executor=None, alerts=None, fund_fn=None):
    async def cap():
        return equity

    async def alert(kind, msg, data=None):
        if alerts is not None:
            alerts.append((kind, msg))

    return IronFlyRunner(KEY, params, feed, executor or TestExec(feed, clock), clock,
                         equity_fn=cap, alert_fn=alert, fund_fn=fund_fn)


async def _clean():
    async with session_scope() as s:
        await s.execute(delete(IronFlySession).where(IronFlySession.strategy_key == KEY))
        await s.execute(delete(TradeRecord).where(TradeRecord.strategy_key == KEY))
        await s.execute(delete(SystemFlag).where(SystemFlag.key == store._HALT_FLAGS[KEY]))


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    await init_db()
    fly_fakes.reset()                    # a fresh fake Alpaca for every test

    async def never(*a, **kw):           # XSP is cash-settled: never broker expiry evidence
        raise AssertionError("XSP read broker expiry evidence")
    from app.strategies.iron_fly import expiry_evidence
    monkeypatch.setattr(expiry_evidence, "reconcile_expiry", never)
    await _clean()
    yield
    await _clean()


async def trades():
    async with session_scope() as s:
        return (await s.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY).order_by(TradeRecord.id))).scalars().all()


def leg(s, role):
    return next(l for l in s["legs"] if l["role"] == role)


def entry_fills(s):
    return [f for f in s["fills"] if f["kind"] == "entry"]


def assert_cash_settled(s, px):
    """Every leg still open at the close settled at intrinsic against ``px`` (a
    non-order fill, no fee), and the books agree with Alpaca's order fills."""
    assert s["status"] == "settled", s["reason"]
    assert s["settlement_price"] == pytest.approx(px)
    for l in s["legs"]:
        if l["status"] == "settled":
            assert l["exit_reason"] == "settlement"
            assert l["exit_price"] == pytest.approx(L.intrinsic(l["right"], l["strike"], px))
    settles = [f for f in s["fills"] if f["kind"] == "settle"]
    assert settles and all(f["fee"] == 0.0 and f["order_id"] is None for f in settles)
    assert not [f for f in s["fills"] if f["kind"] == "pre_settlement"]
    assert "exit_policy" not in (s["reconciliation"] or {})           # not broker expiry
    rec = s["reconciliation"]
    assert rec["ok"], rec
    assert rec["broker"]["checked"] == "Alpaca app-owned fills vs session order fills"


# --- held to cash settlement --------------------------------------------------------

@pytest.fixture(autouse=True)
def _settlement_activities(scripted_no_activities):
    """The next-day settlement true-up's Alpaca read is scripted as "nothing posted"
    here (tests/test_xsp_settlement_trueup.py covers it)."""
    return scripted_no_activities

@pytest.mark.asyncio
async def test_held_fly_settles_at_intrinsic_against_the_close():
    clock = SimClock(at(D, 9, 0))
    feed = XspFeed(clock, flat(600.2))
    s = await make(clock, feed).run_session(D)
    assert s["ticker"] == "XSP" and s["body_strike"] == 600.0
    assert [(l["role"], l["strike"]) for l in s["legs"]] == [
        ("short_call", 600.0), ("short_put", 600.0), ("long_call", 610.0), ("long_put", 590.0)]
    assert all(l["occ"].startswith("XSP") for l in s["legs"])
    assert all(l["status"] == "settled" for l in s["legs"])
    assert_cash_settled(s, 600.2)
    # Read only after the close + settlement delay, then booked at once.
    assert feed.settle_reads and min(feed.settle_reads) >= at(D, 16, 1)
    assert s["closed_time"] >= at(D, 16, 1)
    gross = L.fly_settlement_pnl(s["legs"], 600.2, 1)
    assert s["realized_pnl"] == pytest.approx(gross - 4.0, abs=0.02)   # 4 entry fees
    assert s["realized_pnl"] > 0
    assert s["max_loss"] == pytest.approx((10 - s["net_credit"]) * 100, abs=0.01)
    trs = await trades()
    assert len(trs) == 4 and all(t.status == "closed" and t.transmitted for t in trs)
    assert sum(t.pnl for t in trs) == pytest.approx(s["realized_pnl"], abs=0.02)
    # Only entry combos were sent (incl. unfilled concession steps): settlement is not an order.
    assert all(b.get("order_class") == "mleg" for b in fly_fakes.CURRENT.bodies)
    # The Strategies screen books it from the session (fees and settlement included).
    from app.services.strategy_positions import holdings
    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    h = await holdings(XspIronFlyStrategy(P), D)
    assert h["realized_pnl"] == pytest.approx(s["realized_pnl"], abs=0.02)
    assert h["positions"] == [] and len(h["closed_positions"]) == 4


@pytest.mark.asyncio
async def test_stopped_short_then_the_rest_settles():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    s = await make(clock, XspFeed(clock, path)).run_session(D)
    sc, sp, lc, lp = (leg(s, r) for r in L.ROLES)
    assert sc["status"] == "stopped" and sc["exit_reason"] == "stop"
    assert sc["exit_price"] >= sc["stop_level"] - 1e-9
    assert sc["stop_level"] == pytest.approx(1.5 * sc["entry_price"], abs=1e-4)
    # The put short was never stopped, and settles; the wings are never stopped.
    assert sp["status"] == "settled" and lc["status"] == "settled" and lp["status"] == "settled"
    assert_cash_settled(s, 603.5)
    stop_fills = [f for f in s["fills"] if f["kind"] == "stop"]
    assert len(stop_fills) == 1 and stop_fills[0]["side"] == "BUY" and stop_fills[0]["order_id"]
    # Realized = the stop's order P&L + the settled legs at intrinsic, less 5 fees.
    assert s["realized_pnl"] == pytest.approx(sum(l["pnl"] for l in s["legs"]), abs=0.02)


@pytest.mark.asyncio
async def test_unfilled_stop_close_settles_at_the_close():
    clock = SimClock(at(D, 9, 0))
    feed = XspFeed(clock, lambda t: 600.0 if t < at(D, 11) else ramp(
        at(D, 11), at(D, 13), 600.0, 596.0)(t))
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (4.20, 4.32) if t >= at(D, 10, 30) else None
    s = await make(clock, feed, executor=_StuckCallStop(feed, clock)).run_session(D)
    sc, sp = leg(s, "short_call"), leg(s, "short_put")
    # The call's stop fired but never filled: it stays on and settles at the close...
    assert sc["stop_triggered_at"] is not None and sc["exit_reason"] == "settlement"
    # ...while the put's stop was still watched and fired on the afternoon slide.
    assert sp["status"] == "stopped"
    assert_cash_settled(s, 596.0)


@pytest.mark.asyncio
async def test_restart_mid_position_recovers_legs_and_settles():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 13, 0), 600.0, 603.5)
    await _run_until(make(clock, XspFeed(clock, path)).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open"
    stops_before = {l["role"]: l.get("stop_level") for l in mid["legs"]}
    feed2 = XspFeed(clock, path)                    # new process: same DB
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2).run_session(D)
    assert s["id"] == mid["id"] and len(entry_fills(s)) == 4      # no second entry
    assert {l["role"]: l.get("stop_level") for l in s["legs"]} == stops_before
    assert leg(s, "short_call")["status"] == "stopped"            # stop still enforced
    assert_cash_settled(s, 603.5)


@pytest.mark.asyncio
async def test_unsettled_prior_day_settles_on_restart():
    clock = SimClock(at(D, 9, 0))
    alerts = []
    feed = XspFeed(clock, flat(600.2), settle_none=True)
    s = await make(clock, feed, replace(P, settlement_timeout_minutes=5),
                   alerts=alerts).run_session(D)
    assert s["status"] == "open" and "settlement price unavailable" in s["reason"]
    assert ("xsp_fly_settlement", s["reason"]) in alerts
    assert all(t.status == "open" for t in await trades())
    nxt = D + timedelta(days=1)
    clock.t = at(nxt, 8, 0)
    feed2 = XspFeed(clock, flat(600.2))
    await feed2.contracts("XSP", D)
    runner = make(clock, feed2)
    await runner.recover_stale(nxt)
    s = await store.get_session(KEY, D)
    assert_cash_settled(s, 600.2)
    assert all(t.status == "closed" for t in await trades())
    assert not await store.unfinished_before(KEY, nxt)


@pytest.mark.asyncio
async def test_unsettled_prior_day_does_not_block_the_next_entry():
    """Unlike SPY (whose shares may still be delivered), an unsettled XSP day carries no
    exposure into the next one: the next entry is not held back for it."""
    clock = SimClock(at(D, 9, 0))
    await make(clock, XspFeed(clock, flat(600.2), settle_none=True),
               replace(P, settlement_timeout_minutes=5)).run_session(D)
    nxt = D + timedelta(days=1)
    clock.t = at(nxt, 9, 45)
    feed2 = XspFeed(clock, flat(600.2), settle_none=True)
    plan, why, _perm = await make(clock, feed2)._plan(nxt, cal.close_time(nxt))
    assert plan, why


@pytest.mark.asyncio
async def test_unbid_long_wing_is_abandoned_at_zero_during_unwind():
    """Leg-in: the wings fill, the put body never does. The leg is completed first (fresh
    mid x5, then marketable for 60 s); when it still can't pair up, everything is unwound
    and the strategy halts with an alert (user rule 2026-12-08). The long call has no
    bid: it is worthless and defined-risk, so the unwind books it at 0 (left with Alpaca
    to expire) instead of failing on it."""
    clock = SimClock(at(D, 9, 0))
    feed = XspFeed(clock, flat())
    feed.overrides[feed.sym(D, "C", 610)] = lambda t: (0.0, 0.10)
    s = await make(clock, feed, executor=_NoPutBody(feed, clock, supports_combo=False)).run_session(D)
    assert s["status"] == "error" and "could not be completed" in s["reason"], s["reason"]
    assert "could not be completed" in (await store.halt_reason(key=KEY) or "")
    abandon = [f for f in s["fills"] if f["kind"] == "abandon"]
    assert len(abandon) == 1
    a = abandon[0]
    assert (a["role"], a["side"], a["qty"], a["price"], a["fee"], a["order_id"]) == (
        "long_call", "SELL", 1, 0.0, 0.0, None)
    lc = leg(s, "long_call")
    assert lc["qty"] == 0
    # The wing's whole premium is lost; Alpaca still holds the worthless wing.
    entry = next(f for f in entry_fills(s) if f["role"] == "long_call")
    assert entry["price"] == pytest.approx(0.10)
    assert store.expected_broker(s)[lc["occ"].replace(" ", "")] == 1
    assert s["realized_pnl"] == pytest.approx(s["extra_pnl"] - s["fees"])
    assert await trades() == []


@pytest.mark.asyncio
async def test_pre_close_flatten_leaves_an_unbid_wing_to_settle():
    clock = SimClock(at(D, 9, 0))
    s = await make(clock, XspFeed(clock, flat(600.4)),
                   replace(P, close_before_settlement=True)).run_session(D)
    shorts = [leg(s, r) for r in L.SHORT_ROLES]
    assert all(l["status"] == "closed" and l["exit_reason"] == "pre_settlement" for l in shorts)
    t = datetime.fromisoformat(shorts[0]["exit_time"])
    assert at(D, 15, 58) <= t < at(D, 16, 0)
    # Two minutes out the 10-point wings have no bid: they are left to cash-settle
    # (worthless here) instead of being sold at a made-up price.
    for r in L.LONG_ROLES:
        assert leg(s, r)["exit_reason"] in ("pre_settlement", "settlement")
    assert s["status"] in ("closed", "settled") and s["reconciliation"]["ok"]


# --- sizing and ticks ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_sizes_from_the_fund_snapshot_floor_fund_over_3000():
    """XSP sizes floor(fund / $3,000) flies from the snapshot (the user, 2026-12-22; was
    $5,000), then the buying-power and per-fly loss checks."""
    alloc = fa.compute(37000.0, {KEY: 100.0})[KEY]
    assert (alloc["fund"], alloc["position"], alloc["unit"], alloc["per_unit"]) == (
        37000.0, 12, "fly", 3000.0)
    seen = []

    async def fund_fn(d):
        seen.append(d)
        return fa.FundSizing(snapshot_date=d, equity=74000.0, percent=50.0, fund=37000.0,
                             position=alloc["position"], unit="fly", per_unit=3000.0)
    clock = SimClock(at(D, 9, 0))
    runner = make(clock, XspFeed(clock, flat(600.2)),
                  replace(P, max_daily_loss_per_contract=2500), fund_fn=fund_fn)
    plan, why, _ = await runner._plan(D, cal.close_time(D))
    assert plan, why
    by_bp = int(37000.0 // plan["max_loss_est"])
    assert plan["qty"] == min(12, by_bp) and plan["sizing"]["by_equity"] == 12
    assert plan["fund"] == {"snapshot_date": D.isoformat(), "equity": 74000.0,
                            "percent": 50.0, "fund": 37000.0, "position": 12}
    s = await runner.run_session(D)
    assert seen and s["contracts"] == plan["qty"]
    assert s["reconciliation"]["fund"]["position"] == 12
    assert runner._daily_loss_limit(s) == 2500.0 * s["contracts"]


@pytest.mark.asyncio
async def test_fund_too_small_skips():
    async def fund_fn(d):
        return fa.FundSizing(snapshot_date=d, equity=8000.0, percent=50.0, fund=4000.0,
                             position=0, unit="fly", per_unit=5000.0)
    clock = SimClock(at(D, 9, 0))
    s = await make(clock, XspFeed(clock, flat()), fund_fn=fund_fn).run_session(D)
    # A snapshot that sized 0 (a fund of $0 or less, or one made before the minimum rule).
    assert s["status"] == "skipped" and "fund snapshot sized 0 flies (fund $4,000.00)" in s["reason"]


@pytest.mark.asyncio
async def test_executor_rounds_xsp_limits_to_a_nickel_from_three_dollars():
    clock = SimClock(at(D, 10, 0))
    feed = XspFeed(clock, flat(600.0))
    await feed.contracts("XSP", D)
    ex = TestExec(feed, clock)
    sym = feed.sym(D, "C", 600)
    leg_ = {"role": "short_call", "symbol": sym, "occ": occ_for(D, "C", 600, "XSP"),
            "action": "SELL"}
    await ex.single(leg_, "BUY", 1, 3.07)
    await ex.single(leg_, "BUY", 1, 2.97)
    limits = [b["limit_price"] for b in fly_fakes.CURRENT.bodies]
    assert limits == ["3.10", "2.97"]
    assert fly_fakes.CURRENT.bodies[0]["symbol"].startswith("XSP")


def test_xsp_broker_stop_prices_use_xsp_ticks():
    clock = SimClock(at(D, 10, 0))
    runner = make(clock, XspFeed(clock, flat()), replace(P, broker_stops=True))
    trigger, limit = runner._broker_stop_prices({"stop_level": 4.12})
    assert (trigger, limit) == (4.00, 4.50)          # 4.02 down / 4.532 down to $0.05 (<= cap)
    trigger, limit = runner._broker_stop_prices({"stop_level": 2.40})
    assert (trigger, limit) == (2.30, 2.70)          # under $3: pennies


def test_runner_refuses_any_underlying_but_xsp():
    clock = SimClock(at(D, 10, 0))
    feed = XspFeed(clock, flat())
    with pytest.raises(ValueError, match="XSP only"):     # SPY removed (ADR-0013)
        IronFlyRunner(KEY, replace(P, ticker="SPY"), feed, TestExec(feed, clock), clock,
                      equity_fn=None)
    assert not hasattr(make(clock, feed), "physical_delivery")   # SPY path removed


# --- review fixes: combo pennies, nickel stop closes ---------------------------------
@pytest.mark.asyncio
async def test_xsp_combo_limits_are_pennies_and_single_legs_round_to_nickels():
    """By design multi-leg XSP credits stay penny-priced (a real XSP combo filled at a
    penny limit on Alpaca paper, 2026-11-25); a single XSP leg from $3.00 trades in nickels."""
    clock = SimClock(at(D, 9, 0))
    feed = XspFeed(clock, flat(600.2))
    s = await make(clock, feed, replace(P, entry_price_basis="mid")).run_session(D)
    combos = [b["limit_price"] for b in fly_fakes.CURRENT.bodies if b.get("order_class") == "mleg"]
    assert combos == ["-3.77", "-3.72", "-3.67"]             # mid, then 0.05 concessions
    assert any(round(abs(float(c)) * 100) % 5 for c in combos)  # not nickel-rounded
    assert s["net_credit"] == pytest.approx(3.69)
    n = len(fly_fakes.CURRENT.bodies)
    ex = TestExec(feed, clock)
    leg_ = {"role": "short_call", "symbol": feed.sym(D, "C", 600),
            "occ": occ_for(D, "C", 600, "XSP"), "action": "SELL"}
    await ex.single(leg_, "BUY", 1, 3.01)
    await ex.single(leg_, "SELL", 1, 3.09)
    await ex.single(leg_, "BUY", 1, 2.98)
    assert [b["limit_price"] for b in fly_fakes.CURRENT.bodies[n:]] == ["3.05", "3.05", "2.98"]


@pytest.mark.asyncio
async def test_xsp_stop_close_is_priced_on_the_nickel_within_the_cap():
    """A stub-wide quote 4.51/9.00: the cap is bid + max(0.30, 10%) = 4.961. A penny
    limit (4.97) would be rounded up to 5.00 by the executor, past the cap; the XSP stop
    close is priced on the nickel and rounded down, 4.95."""
    clock = SimClock(at(D, 11, 0))
    feed = XspFeed(clock, flat(600.0))
    await feed.contracts("XSP", D)
    sym = feed.sym(D, "C", 600)
    feed.overrides[sym] = lambda t: (4.51, 9.00)
    runner = make(clock, feed)
    s = {"session_date": D, "close_time": at(D, 16), "fills": [], "fees": 0.0, "status": "open"}
    leg_ = {"role": "short_call", "symbol": sym, "occ": occ_for(D, "C", 600, "XSP"),
            "action": "SELL", "qty": 1, "stop_attempts": 0}
    got, _px, _nb = await runner._close_qty(s, leg_, 1, "stop", clock.now())
    assert got == 0
    body = fly_fakes.CURRENT.bodies[-1]
    assert (body["side"], body["limit_price"]) == ("buy", "4.95")
    assert float(body["limit_price"]) <= 4.51 + 0.451 + 1e-9
    # SPY is unchanged: the same quote prices in pennies, rounded up.
    assert L.stop_close_limit(4.51, 9.00, through=0.05, tick=0.01, attempt=0) == pytest.approx(4.97)
    assert L.stop_close_limit(4.51, 9.00, through=0.05, tick=0.05, attempt=0,
                              cap_rounding="down") == pytest.approx(4.95)
