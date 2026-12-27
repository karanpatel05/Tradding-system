"""SPY iron fly on Alpaca paper (fake Alpaca): real-order executor semantics, the runner
end to end in alpaca_paper mode, restart recovery, EOD reconciliation, the expiry-aware
ledger, and activation gating. No network (broker expiry evidence is scripted).

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_flya.db ../.venv/bin/python -m pytest tests/test_iron_fly_alpaca.py
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.broker import ledger
from app.db.base import init_db, session_scope
from app.db.models import SystemFlag, TradeRecord, IronFlySession
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor, occ
from tests.test_iron_fly_sim import (D, P, PRE, FakeFeed, SimClock, assert_booked, at,
                                     bid_wings_late, book_next_morning, flat, make, ramp)
from tests import fly_fakes
from tests.fly_fakes import FakeAlpaca, stub_expiry

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

ET = ZoneInfo("America/New_York")
KEY = "xsp_iron_fly"
PA = replace(P, mode="alpaca_paper")


async def _clean():
    async with session_scope() as s:
        await s.execute(delete(IronFlySession))
        await s.execute(delete(TradeRecord).where(TradeRecord.strategy_key == KEY))
        await s.execute(delete(SystemFlag).where(SystemFlag.key == store.HALT_FLAG))


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)             # never the real Alpaca records; pending by default
    await _clean()
    yield
    await _clean()


async def _legs(clock, feed):
    """The day's four legs as the runner builds them (symbols bound to the fake)."""
    cs = await feed.contracts("XSP", D)
    by = {(c.right, c.strike): c for c in cs}
    legs = L.build_fly(600.0, 610.0, 590.0)
    for l in legs:
        c = by[(l["right"], l["strike"])]
        l.update(symbol=c.symbol, occ=c.occ)
    return legs


def ex_for(clock, feed, alp, **kw):
    return AlpacaFlyExecutor(alp, feed, clock, window=2.0, step=0.5, cancel_wait=2.0, **kw)


# --- executor -------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _settlement_activities(scripted_no_activities):
    """The next-day settlement true-up's Alpaca read is scripted as "nothing posted"
    here (tests/test_xsp_settlement_trueup.py covers it)."""
    return scripted_no_activities

@pytest.mark.asyncio
async def test_combo_sends_negative_credit_limit_and_returns_real_leg_fills():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    q = {l["role"]: feed.quote(l["symbol"]) for l in legs}
    nat = q["short_call"].bid + q["short_put"].bid - q["long_call"].ask - q["long_put"].ask
    res = await ex_for(clock, feed, alp).combo(legs, 1, nat, max_age=5)
    body = alp.bodies[0]
    assert body["order_class"] == "mleg" and body["time_in_force"] == "day"
    assert float(body["limit_price"]) == pytest.approx(-round(nat, 2))   # negative = credit
    assert [(x["side"], x["position_intent"]) for x in body["legs"]] == [
        ("sell", "sell_to_open"), ("sell", "sell_to_open"), ("buy", "buy_to_open"),
        ("buy", "buy_to_open")]
    assert res.status == "filled" and res.filled_qty == 1
    assert res.prices["short_call"] == pytest.approx(q["short_call"].bid)
    assert res.prices["long_put"] == pytest.approx(q["long_put"].ask)


@pytest.mark.asyncio
async def test_combo_partial_cancels_the_rest_and_reports_filled_qty():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    alp.fill_cap, alp.fill_once = 1, True
    res = await ex_for(clock, feed, alp).combo(legs, 3, 0.5, max_age=5)
    # 1 of 3 fills, the window ends, the rest is cancelled
    assert res.status == "partial" and res.filled_qty == 1
    o = alp.orders["o1"]
    assert o["status"] == "canceled" and int(o["filled_qty"]) == res.filled_qty


@pytest.mark.asyncio
async def test_rejected_order_is_reported_and_nothing_assumed():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    alp.reject = "index options are not enabled"
    res = await ex_for(clock, feed, alp).combo(legs, 1, 1.0, max_age=5)
    assert res.status == "rejected" and res.filled_qty == 0
    assert "index options are not enabled" in res.detail


@pytest.mark.asyncio
async def test_unknown_submit_state_is_resolved_by_client_order_id():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    alp.unknown = True
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "filled"          # found the landed order, read its real fill


@pytest.mark.asyncio
async def test_fill_that_lands_during_the_cancel_is_counted():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    alp.open_polls = 10**6                  # never fills while polled
    alp.fill_on_cancel = True
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "filled" and alp.orders["o1"]["status"] == "filled"


@pytest.mark.asyncio
async def test_stop_close_is_single_leg_buy_to_close_on_the_tick():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    sc = legs[0]
    q = feed.quote(sc["symbol"])
    res = await ex_for(clock, feed, alp).single(sc, "BUY", 1, q.ask + 0.03, max_age=30)
    b = alp.bodies[0]
    assert (b["side"], b["position_intent"], b["type"], b["time_in_force"]) == (
        "buy", "buy_to_close", "limit", "day")
    lim = float(b["limit_price"])
    assert lim >= q.ask + 0.03 - 1e-9                                 # rounded up
    assert lim == pytest.approx(round(lim, 2))                       # SPY: pennies
    assert res.status == "filled" and res.prices["short_call"] == pytest.approx(q.ask)


def test_option_tick_is_a_penny_at_every_premium():
    from app.strategies.iron_fly.alpaca_executor import option_tick
    assert {option_tick(p) for p in (0.03, 2.99, 3.00, 7.2)} == {0.01}


@pytest.mark.asyncio
async def test_stale_quote_blocks_submission():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    feed.overrides[legs[0]["symbol"]] = lambda t: (2.0, 2.1, t - timedelta(seconds=60))
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "unfilled" and "stale" in res.detail and alp.bodies == []


# --- runner end to end ------------------------------------------------------------
def _runner(clock, feed, alp, params=PA, **kw):
    ex = ex_for(clock, feed, alp)
    return make(clock, feed, params, executor=ex, **kw)


async def _bound_fake(clock, feed):
    alp = FakeAlpaca(feed)
    alp.bind(await _legs(clock, feed))
    return alp


@pytest.mark.asyncio
async def test_day_on_alpaca_entry_stop_and_cash_settlement():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "settled" and s["mode"] == "alpaca_paper"
    sc = next(l for l in s["legs"] if l["role"] == "short_call")
    assert sc["status"] == "stopped" and sc["exit_price"] >= sc["stop_level"] - 1e-9
    kinds = [b.get("order_class") or b["position_intent"] for b in alp.bodies]
    # No wing stops, and nothing is sent at the bell: the rest cash-settles (not an
    # order, so Alpaca still shows those legs until it posts the settlement).
    assert kinds[-1] == "buy_to_close" and kinds.count("buy_to_close") == 1
    assert len(await alp.positions()) == 3
    async with session_scope() as db:
        trs = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY))).scalars().all()
    assert len(trs) == 4 and all(t.transmitted and " " not in t.symbol for t in trs)
    assert {t.symbol for t in trs} == {occ(l) for l in s["legs"]}


@pytest.mark.asyncio
async def test_eod_reconciliation_flags_a_fill_the_session_never_saw():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    bid_wings_late(feed)
    alp = await _bound_fake(clock, feed)
    runner = _runner(clock, feed, alp, replace(PRE, mode="alpaca_paper"))
    task = asyncio.ensure_future(runner.run_session(D))
    clock.hold_at(at(D, 12, 0))       # parked until `await task` below
    while clock.now() < at(D, 12, 0) and not task.done():
        await asyncio.sleep(0)
    assert not task.done()
    alp.extra[occ((await _legs(clock, feed))[2])] = 1     # a stray long-call fill
    s = await task
    # Every leg was closed by order before the bell, but Alpaca still holds the stray
    # call: the day's reconciliation flags it and the fly halts before the next entry
    # (user, 2026-12-09), naming the symbol and quantity. Nothing is closed.
    assert all(l["status"] == "closed" for l in s["legs"])
    assert s["status"] == "closed" and not s["reconciliation"]["ok"]
    assert any("Alpaca +1 vs session +0" in i for i in s["reconciliation"]["broker"]["issues"])
    halt = await store.halt_reason(key=KEY)
    stray = occ((await _legs(clock, feed))[2])
    assert halt and stray in halt and "+1" in halt and "order id not identified" in halt
    assert halt == s["reconciliation"]["halt"]


@pytest.mark.asyncio
async def test_a_stray_order_fill_on_a_closed_day_halts_naming_the_order():
    """A tagged single-leg order the session never booked fills on a leg: the end-of-day
    check halts the fly with the symbol, side, quantity and order id, and the next day's
    entry is refused until a human clears it. No order is sent to close it."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    runner = _runner(clock, feed, alp)
    task = asyncio.ensure_future(runner.run_session(D))
    clock.hold_at(at(D, 12, 0))
    while clock.now() < at(D, 12, 0) and not task.done():
        await asyncio.sleep(0)
    sym = occ((await _legs(clock, feed))[2])                 # the long call's contract
    alp.orders["ostray"] = {"id": "ostray", "status": "filled", "filled_qty": "1",
                            "filled_avg_price": "0.20", "polls": 0, "legs": [],
                            "client_order_id": "tsys-xsp_iron_fly-manual",
                            "body": {"symbol": sym, "side": "buy", "qty": "1",
                                     "type": "limit", "limit_price": "0.20",
                                     "position_intent": "buy_to_open"}}
    sent = len(alp.bodies)
    s = await task
    assert s["status"] == "settled" and not s["reconciliation"]["ok"]
    halt = await store.halt_reason(key=KEY)
    assert halt and f"{sym} buy 1 (order ostray)" in halt and "until a human clears" in halt
    assert len(alp.bodies) == sent                           # nothing sent to close it
    d2 = D + timedelta(days=1)
    clock.t = at(d2, 9, 0)
    s2 = await _runner(clock, FakeFeed(clock, flat(600.0)), alp).run_session(d2)
    assert s2["status"] == "skipped" and "halted until cleared" in s2["reason"]
    assert "ostray" in s2["reason"]


async def _crash_at(coro, clock, when):
    task = asyncio.ensure_future(coro)
    while clock.now() < when and not task.done():
        await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_restart_resumes_when_alpaca_matches():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    await _crash_at(_runner(clock, feed, alp).run_session(D), clock, at(D, 11, 0))
    assert (await store.get_session(KEY, D))["status"] == "open"
    # Clean restart: same fake Alpaca, fresh runner -> resumes and holds to settlement.
    sent = len(alp.bodies)
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await _runner(clock, feed2, alp).run_session(D)
    assert s["status"] == "settled" and not await store.halt_reason(key=KEY)
    assert len(alp.bodies) == sent                            # nothing re-entered or sent


@pytest.mark.asyncio
async def test_restart_with_an_unrecorded_alpaca_fill_halts_the_fly():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    await _crash_at(_runner(clock, feed, alp).run_session(D), clock, at(D, 11, 0))
    legs = await _legs(clock, feed)
    alp.extra[occ(legs[0])] = 1             # e.g. a stop fill that landed after the crash
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await _runner(clock, feed2, alp).run_session(D)
    assert s["status"] == "error" and "Alpaca positions differ" in s["reason"]
    assert await store.halt_reason(key=KEY) == s["reason"]


@pytest.mark.asyncio
async def test_restart_cancels_orders_a_crash_left_working():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    await _crash_at(_runner(clock, feed, alp).run_session(D), clock, at(D, 11, 0))
    legs = await _legs(clock, feed)
    await alp.submit({"symbol": occ(legs[0]), "qty": "1", "side": "buy", "type": "limit",
                      "limit_price": "0.05", "time_in_force": "day",
                      "position_intent": "buy_to_close"}, "leg", 1)
    alp.open_polls = 10**6
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    task = asyncio.ensure_future(_runner(clock, feed2, alp).run_session(D))
    while clock.now() < at(D, 11, 5) and not task.done():
        await asyncio.sleep(0)
    assert not task.done()
    assert alp.orders["o2"]["status"] == "canceled"
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_unreadable_stop_close_halts_the_fly_and_stops_managing():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    alp.unreadable_intents = {"buy_to_close"}   # the entry reads fine; the stop does not
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "error" and "stop close for short_call state unknown" in s["reason"]
    assert await store.halt_reason(key=KEY)
    assert s["realized_pnl"] is None         # left for a human, not booked over


@pytest.mark.asyncio
async def test_rejected_entry_skips_the_day_with_nothing_open():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    alp.reject = "options trading level too low"
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "skipped" and "options trading level too low" in s["reason"]
    assert await alp.positions() == {}


@pytest.mark.asyncio
async def test_legacy_sim_session_is_never_managed_by_the_alpaca_executor():
    """An open fly recorded by the old simulator (mode "sim") must not get orders sent
    to Alpaca: it is left untouched with an alert."""
    clock = SimClock(at(D, 11, 0))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    for l in legs:
        l.update(qty=1, status="open", entry_price=1.0)
    await store.create_session(KEY, D, status="open", mode="sim", legs=legs,
                               close_time=at(D, 16, 0), contracts=1)
    alp = FakeAlpaca(feed)
    alerts = []
    s = await _runner(clock, feed, alp, alerts=alerts).run_session(D)
    assert s["status"] == "mode_mismatch" and alp.bodies == []
    assert any(k == "xsp_fly_mode_mismatch" for k, _ in alerts)
    assert (await store.get_session(KEY, D))["status"] == "open"           # untouched


# --- ledger expiry --------------------------------------------------------------
def test_option_expired_rule_cash_settled_roots_only():
    from datetime import date as _d
    t = lambda d, hh, mm, ss=0: datetime.combine(d, time(hh, mm, ss), tzinfo=ET)  # noqa: E731
    sym = "XSP261123C00600000"
    assert not ledger.option_expired(sym, t(D, 15, 59, 59))
    assert ledger.option_expired(sym, t(D, 16, 0, 0))
    assert ledger.option_expired(sym, t(D + timedelta(days=1), 9, 0))
    assert ledger.option_expired("SPXW261123P05000000", t(D, 16, 1))
    # 23:30 ET is 04:30 UTC the next day: the ET date still decides.
    from datetime import timezone as _tz
    late = t(D - timedelta(days=1), 23, 30).astimezone(_tz.utc)
    assert not ledger.option_expired(sym, late)
    # Physically settled equity/ETF options are never dropped (assignment into shares).
    assert not ledger.option_expired("QQQ261123P00590000", t(D + timedelta(days=3), 9, 0))
    assert not ledger.option_expired("SPY", t(D + timedelta(days=9), 9, 0))
    # Half day (2026-11-27 closes 13:00 ET).
    hd = _d(2026, 11, 27)
    assert not ledger.option_expired("XSP261127C00600000", t(hd, 12, 59))
    assert ledger.option_expired("XSP261127C00600000", t(hd, 13, 0))


@pytest.mark.asyncio
async def test_app_net_positions_drops_expired_options(monkeypatch):
    orders = [{"order_class": "mleg", "client_order_id": "tsys-a", "legs": [
        {"symbol": "XSP261123C00600000", "side": "sell", "filled_qty": "1"},
        {"symbol": "XSP261123C00610000", "side": "buy", "filled_qty": "1"}]},
        {"client_order_id": "tsys-b", "symbol": "SPY", "side": "buy", "filled_qty": "5"}]

    async def fake_orders(status="all", **_):
        return orders
    monkeypatch.setattr(ledger, "app_orders", fake_orders)
    before = datetime.combine(D, time(15, 0), tzinfo=ET)
    after = datetime.combine(D, time(16, 5), tzinfo=ET)
    assert await ledger.app_net_positions(now=before) == {
        "XSP261123C00600000": -1, "XSP261123C00610000": 1, "SPY": 5}
    assert await ledger.app_net_positions(now=after) == {"SPY": 5}
    assert len(await ledger.app_net_positions(now=after, include_expired=True)) == 3


# --- activation gating ------------------------------------------------------------
def test_alpaca_mode_activation_requires_order_routing(monkeypatch):
    from app.config import get_settings
    from app.strategies.iron_fly import XspIronFlyStrategy
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor as AFE
    from app.strategies.iron_fly.params import IronFlyParams
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "k")
    monkeypatch.setattr(s, "apca_api_secret_key", "s")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    strat = XspIronFlyStrategy(IronFlyParams(ticker="XSP", mode="alpaca_paper"))
    monkeypatch.setattr(s, "enable_live_orders", False)
    assert "ENABLE_LIVE_ORDERS" in strat.activation_block_reason()
    monkeypatch.setattr(s, "enable_live_orders", True)
    assert strat.activation_block_reason() is None
    assert isinstance(strat.build_runner().ex, AFE)
    assert strat.execution_label() == "Alpaca paper"
    monkeypatch.setattr(s, "apca_api_base_url", "https://api.alpaca.markets")
    assert "paper lock" in strat.activation_block_reason()


# --- review fixes ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_that_does_not_take_is_unknown_not_unfilled():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.bind(legs)
    alp.open_polls = 10**6                   # never fills while polled

    async def stuck_cancel(oid):             # the cancel is ignored: still working
        return None
    alp.cancel = stuck_cancel
    ex = ex_for(clock, feed, alp)
    res = await ex.combo(legs, 1, 0.5, max_age=5)
    assert res.status == "unknown" and "after cancel" in res.detail
    res = await ex.single(legs[0], "BUY", 1, 5.0, max_age=30)
    assert res.status == "unknown"


@pytest.mark.asyncio
async def test_rejected_stop_close_alerts_once_and_keeps_retrying():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    real_submit = alp.submit

    async def reject_stops(body, intent, qty):
        if body.get("position_intent") == "buy_to_close":
            return {"transmitted": False, "detail": "rejected by Alpaca: test"}
        return await real_submit(body, intent, qty)
    alp.submit = reject_stops
    alerts = []
    s = await _runner(clock, feed, alp, alerts=alerts).run_session(D)
    rejected = [k for k, _ in alerts if k == "xsp_fly_close_rejected"]
    assert len(rejected) == 1                # alerted once, not every tick
    sc = next(l for l in s["legs"] if l["role"] == "short_call")
    # Never closed by an order: still stopping at the bell, then cash-settled.
    assert sc["status"] == "settled" and not sc.get("order_exit_qty")
    assert s["status"] == "settled"


@pytest.mark.asyncio
async def test_boot_reconciliation_with_real_occ_legs_before_and_after_the_close(monkeypatch):
    """The global startup recovery (not just the runner's own check) with real SPY OCC
    symbols: clean while the legs are open, and still clean at 16:05 while the
    physically settled legs wait for the broker's expiry records (neither side drops
    them). Booking confirmed expiries in the ledger: tests/test_legacy_spy_ledger.py."""
    from datetime import datetime as _dt

    from app.config import get_settings
    from app.engine import recovery
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "k")
    monkeypatch.setattr(s, "apca_api_secret_key", "x")
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    syms = {"SPY261123C00600000": ("sell", -1), "SPY261123P00600000": ("sell", -1),
            "SPY261123C00610000": ("buy", 1), "SPY261123P00590000": ("buy", 1)}
    order = {"order_class": "mleg", "client_order_id": "tsys-x", "status": "filled",
             "legs": [{"symbol": k, "side": side, "filled_qty": "1"}
                      for k, (side, _) in syms.items()]}

    async def app_orders(status="all", **_):
        return [order]

    async def account_positions():
        return {k: {"qty": q, "avg_entry_price": 1.0} for k, (_, q) in syms.items()}
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    monkeypatch.setattr(ledger, "account_positions", account_positions)
    async with session_scope() as db:      # this throwaway DB holds other tests' rows
        await db.execute(delete(TradeRecord).where(TradeRecord.transmitted.is_(True)))
        for k, (side, _) in syms.items():
            db.add(TradeRecord(strategy_key=KEY, symbol=k, side=side, quantity=1.0,
                               entry_price=1.0, status="open", transmitted=True))
    # The fly's local side comes from its session's own order fills.
    legs = [{"role": f"r{i}", "symbol": k, "occ": k, "action": side.upper(), "qty": 1}
            for i, (k, (side, _)) in enumerate(syms.items())]
    fills = [{"symbol": k, "side": side.upper(), "qty": 1, "kind": "entry"}
             for k, (side, _) in syms.items()]
    await store.create_session(KEY, D, status="open", mode="alpaca_paper",
                               legs=legs, fills=fills)
    for hh, mm in ((11, 0), (16, 5)):
        monkeypatch.setattr(ledger, "_now",
                            lambda hh=hh, mm=mm: _dt.combine(D, time(hh, mm), tzinfo=ET))
        assert await recovery.run_recovery() is True, (hh, mm)
    assert not await store.halt_reason(key=KEY)



# --- shared order path ------------------------------------------------------------
@pytest.fixture
def routing_on(monkeypatch):
    from app.broker import orders
    from app.config import get_settings
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(st, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(st, "enable_live_orders", True)
    sent = []

    async def fake_transmit(body, ref, what):
        sent.append(body)
        return {"transmitted": True, "order_id": "id1", "ref": ref}

    async def flat_ledger(**kw):
        return {}
    monkeypatch.setattr(orders, "_transmit", fake_transmit)
    monkeypatch.setattr(ledger, "app_net_positions", flat_ledger)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("combo", [False, True])
async def test_order_cannot_transmit_after_preflight_crosses_cutoff(routing_on, monkeypatch, combo):
    from types import SimpleNamespace
    from app.broker import orders
    from app.engine import order_store
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort

    clock = SimClock(at(D, 15, 59, 59))
    cutoff = at(D, 16, 0)
    await store.create_session(KEY, D, mode="alpaca_paper", ticker="XSP", close_time=cutoff)
    monkeypatch.setattr(orders, "time", SimpleNamespace(time=lambda: clock.now().timestamp()))
    original_intent = order_store.record_intent
    async def delayed_intent(*args):
        ref = await original_intent(*args)
        clock.t = cutoff
        return ref
    monkeypatch.setattr(order_store, "record_intent", delayed_intent)
    symbol = f"XSP{D:%y%m%d}C00600000"
    body = {"symbol": symbol, "side": "buy", "position_intent": "buy_to_close", "limit_price": "1.05"}
    if combo:
        body = {"order_class": "mleg", "limit_price": "-1.05",
                "legs": [{"symbol": symbol, "side": "sell"},
                         {"symbol": f"XSP{D:%y%m%d}C00610000", "side": "buy"}]}
    result = await AlpacaPort(KEY).submit(body, "test", 1)
    assert not result["transmitted"] and "cutoff" in result["detail"]
    assert not routing_on and result["ref"] not in await order_store.open_refs()


@pytest.mark.asyncio
async def test_port_sends_the_fly_through_submit_combo_order_with_a_negative_credit(routing_on):
    """Pins the credit sign confirmed on this paper account by the 2026-11-24 test order
    (ef205d21...): Alpaca stored limit_price "-9.5" for a SELL fly and it rested
    unfilled, i.e. a NEGATIVE limit is the least credit accepted."""
    from datetime import date as _date
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    far = _date(2099, 12, 31)                # the port needs the session's cutoff
    await store.create_session(KEY, far, mode="alpaca_paper", ticker="XSP",
                               close_time=at(far, 16, 0))
    body = {"order_class": "mleg", "qty": "1", "type": "limit", "time_in_force": "day",
            "limit_price": "-9.50",
            "legs": [{"symbol": "XSP991231C00715000", "side": "sell"},
                     {"symbol": "XSP991231P00715000", "side": "sell"},
                     {"symbol": "XSP991231C00725000", "side": "buy"},
                     {"symbol": "XSP991231P00705000", "side": "buy"}]}
    out = await AlpacaPort(KEY).submit(body, "fly_open", 1)
    assert out["transmitted"] and out["order_id"] == "id1"
    (sent,) = routing_on
    assert sent["order_class"] == "mleg" and sent["limit_price"] == "-9.5"
    assert [(x["symbol"], x["side"], x["position_intent"]) for x in sent["legs"]] == [
        ("XSP991231C00715000", "sell", "sell_to_open"),
        ("XSP991231P00715000", "sell", "sell_to_open"),
        ("XSP991231C00725000", "buy", "buy_to_open"),
        ("XSP991231P00705000", "buy", "buy_to_open")]


@pytest.mark.asyncio
async def test_single_leg_helper_submits_a_limit_close_only_when_routing_is_enabled(routing_on, monkeypatch):
    from app.broker import orders
    out = await orders.submit_option_order("SPY261124C00715000", "BUY", 1, limit_price=3.456,
                                           position_intent="buy_to_close",
                                           strategy_key=KEY, reason="stop")
    assert out["transmitted"]
    b = routing_on[-1]
    assert (b["symbol"], b["side"], b["type"], b["limit_price"], b["time_in_force"],
            b["position_intent"]) == ("SPY261124C00715000", "buy", "limit", "3.46", "day",
                                      "buy_to_close")

    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    off = await orders.submit_option_order("SPY261124C00715000", "BUY", 1, limit_price=3.5,
                                           position_intent="buy_to_close")
    assert not off["transmitted"] and "ENABLE_LIVE_ORDERS" in off["detail"]


# --- BACKEND review round 2 -------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["missing", "error"])
async def test_unresolved_post_state_is_unknown_never_rejected(lookup):
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.unknown, alp.lookup = True, lookup
    ex = ex_for(clock, feed, alp)
    res = await ex.combo(legs, 1, 0.5, max_age=5)
    assert res.status == "unknown" and "state unknown" in res.detail
    res = await ex.single(legs[0], "BUY", 1, 5.0, max_age=30)
    assert res.status == "unknown"


@pytest.mark.asyncio
async def test_transmitted_without_an_order_id_is_unknown():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.no_id = True
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "filled"                 # resolved through its tagged id
    alp.lookup = "missing"
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "unknown" and "without an order id" in res.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["stopped", "suspended", "pending_cancel", ""])
async def test_non_terminal_or_unexpected_status_is_never_read_as_unfilled(status):
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    alp = FakeAlpaca(feed)
    alp.hold_status = status
    res = await ex_for(clock, feed, alp).combo(legs, 1, 0.5, max_age=5)
    assert res.status == "unknown"


@pytest.mark.asyncio
async def test_unknown_entry_halts_the_fly_and_does_not_resend():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    alp.unknown, alp.lookup = True, "error"
    alerts = []
    s = await _runner(clock, feed, alp, alerts=alerts).run_session(D)
    assert s["status"] == "error" and "state unknown" in s["reason"]
    assert await store.halt_reason(key=KEY) == s["reason"]
    assert any(kind == "xsp_fly_error" and s["reason"] in message for kind, message in alerts)
    assert len(alp.bodies) == 1


@pytest.mark.asyncio
async def test_partial_single_leg_stop_closes_over_ticks(monkeypatch):
    from app.strategies.iron_fly.params import IronFlyParams  # noqa: F401
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    params = replace(PA, max_daily_loss_per_contract=2500)
    runner = _runner(clock, feed, alp, params, equity=6_000)
    real_submit = alp.submit

    async def one_per_stop(body, intent, qty):           # each stop order fills 1 only
        if body.get("position_intent") == "buy_to_close":
            alp.fill_cap, alp.fill_once = 1, True
        else:
            alp.fill_cap, alp.fill_once = None, False
        return await real_submit(body, intent, qty)
    alp.submit = one_per_stop
    s = await runner.run_session(D)
    sc = next(l for l in s["legs"] if l["role"] == "short_call")
    assert s["contracts"] == 2 and sc["status"] == "stopped" and sc["exit_qty"] == 2
    stops = [f for f in s["fills"] if f["kind"] == "stop" and f["role"] == "short_call"]
    assert len(stops) == 2 and all(f["qty"] == 1 and f["order_id"] for f in stops)
    assert s["status"] == "settled"
    # 603.5 at the close: the rest settles worthless; the two stop fills keep their P&L.
    await assert_booked(await book_next_morning(runner, clock, monkeypatch))


@pytest.mark.asyncio
async def test_restart_fails_closed_when_working_orders_cannot_be_listed():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    await _crash_at(_runner(clock, feed, alp).run_session(D), clock, at(D, 11, 0))
    alp.list_error = True
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await _runner(clock, feed2, alp).run_session(D)
    assert s["status"] == "error" and "could not list open Alpaca orders" in s["reason"]
    assert await store.halt_reason(key=KEY)


@pytest.mark.asyncio
async def test_error_session_is_booked_only_once_alpaca_matches_it(monkeypatch):
    from app.services import journal
    logged = []
    real_log = journal.log_event

    async def log_event(msg, **kw):
        logged.append((kw.get("level"), msg))
        return await real_log(msg, **kw)
    monkeypatch.setattr(journal, "log_event", log_event)
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    alp.unreadable_intents = {"buy_to_close"}   # the stop's order can't be read -> error
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "error" and "stop close" in s["reason"]
    (stop_oid,) = alp.unreadable_ids             # the stop did fill at Alpaca...
    alp.unreadable_ids.clear()
    alp.orders[stop_oid].update(status="filled", filled_qty="1", filled_avg_price="4.0")
    # ...but the session never recorded it: while Alpaca differs, the error day is left
    # for a human (never booked or settled, no orders sent).
    nxt = D + timedelta(days=1)
    clock.t = at(nxt, 8, 0)
    feed2 = FakeFeed(clock, path)
    await feed2.contracts("XSP", D)
    orders_before = len(alp.bodies)
    await _runner(clock, feed2, alp).recover_stale(nxt)
    assert (await store.get_session(KEY, D))["status"] == "error"
    # Once Alpaca and the session agree again, the XSP day is resolved and cash-settled
    # from the settlement value (still no orders).
    alp.orders[stop_oid]["filled_qty"] = "0"
    alp.orders[stop_oid]["status"] = "canceled"
    await _runner(clock, feed2, alp).recover_stale(nxt)
    s = await store.get_session(KEY, D)
    assert s["status"] == "settled" and s["realized_pnl"] is not None
    assert s["reason"].startswith("resolved after error")
    assert len(alp.bodies) == orders_before
    # Logged clearly for the pre-open check (user: keep auto-booking, log it clearly).
    assert [m for lvl, m in logged if lvl == "warning" and "ERROR DAY AUTO-BOOKED" in m]


@pytest.mark.asyncio
async def test_engine_recovery_mid_entry_counts_session_fills_not_trade_records(monkeypatch):
    """Restart mid-entry: 4 legs filled at Alpaca, no TradeRecords yet -> clean."""
    from datetime import datetime as _dt

    from app.config import get_settings
    from app.engine import recovery
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    monkeypatch.setattr(ledger, "_now", lambda: _dt.combine(D, time(10, 0), tzinfo=ET))
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    fills = [{"symbol": l["symbol"], "side": l["action"], "qty": 1, "kind": "entry"}
             for l in legs]
    await store.create_session(KEY, D, status="entering", mode="alpaca_paper",
                               legs=[dict(l, qty=1) for l in legs], fills=fills)
    held = {occ(l): (-1 if l["action"] == "SELL" else 1) for l in legs}
    order = {"order_class": "mleg", "client_order_id": "tsys-x", "status": "filled",
             "legs": [{"symbol": k, "side": "sell" if q < 0 else "buy", "filled_qty": "1"}
                      for k, q in held.items()]}

    async def app_orders(status="all", **_):
        return [order]

    async def account_positions():
        return {k: {"qty": q, "avg_entry_price": 1.0} for k, q in held.items()}
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    monkeypatch.setattr(ledger, "account_positions", account_positions)
    async with session_scope() as db:
        await db.execute(delete(TradeRecord).where(TradeRecord.transmitted.is_(True)))
    assert await recovery.run_recovery() is True


def test_resume_ignores_routing_but_not_invalid_settings(monkeypatch):
    from app.config import get_settings
    from app.strategies.iron_fly import XspIronFlyStrategy
    from app.strategies.iron_fly.params import IronFlyParams
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    s = XspIronFlyStrategy(IronFlyParams())
    assert s.activation_block_reason() and s.resume_block_reason() is None
    assert XspIronFlyStrategy(IronFlyParams(mode="sim")).resume_block_reason()


@pytest.mark.asyncio
async def test_real_port_lookup_tells_404_from_errors(monkeypatch):
    import httpx

    from app.broker import alpaca_client as ac
    from app.broker.alpaca_client import AlpacaError
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    port = AlpacaPort(KEY)

    async def r404(*a, **k):
        raise AlpacaError(404, "order not found")

    async def r500(*a, **k):
        raise AlpacaError(500, "boom")

    async def rnet(*a, **k):
        raise httpx.ConnectError("down")

    async def rok(*a, **k):
        return {"id": "abc"}
    for fn, want in ((r404, "missing"), (r500, "error"), (rnet, "error"), (rok, "found")):
        monkeypatch.setattr(ac, "request", fn)
        assert (await port.find_by_ref("x"))[0] == want



# --- BACKEND review round 3 -------------------------------------------------------
@pytest.mark.asyncio
async def test_error_during_pre_settlement_flatten_stops_orders_and_settlement():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.4))
    alp = await _bound_fake(clock, feed)
    alp.unreadable_intents = {"buy_to_close"}
    s = await _runner(clock, feed, alp, replace(PRE, mode="alpaca_paper")).run_session(D)
    assert s["status"] == "error" and await store.halt_reason(key=KEY)
    assert "pre_settlement close for short_call state unknown" in s["reason"]
    closes = [b for b in alp.bodies if b.get("position_intent") == "buy_to_close"]
    assert len(closes) == 1                      # no second close after the error
    assert s["realized_pnl"] is None and s["closed_time"] is None


@pytest.mark.asyncio
async def test_unknown_entry_cancels_the_resting_order_by_symbol():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    alp.unknown, alp.lookup, alp.open_polls = True, "error", 10**6
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "error"
    assert alp.orders["o1"]["status"] == "canceled"   # found by symbol, cancelled


@pytest.mark.asyncio
async def test_error_during_entry_is_never_auto_booked():
    clock = SimClock(at(D, 9, 45))
    feed = FakeFeed(clock, flat(600.0))
    legs = await _legs(clock, feed)
    pend = [dict(l, qty=1, status="pending", entry_price=1.0) for l in legs]
    fills = [{"symbol": l["symbol"], "side": l["action"], "qty": 1, "kind": "entry",
              "fee": 1.0} for l in legs]
    await store.create_session(KEY, D, status="error", mode="alpaca_paper", legs=pend,
                               fills=fills, close_time=at(D, 16, 0), contracts=1,
                               reason="entry order state unknown")
    alp = FakeAlpaca(feed)
    alp.extra = {occ(l): (-1 if l["action"] == "SELL" else 1) for l in legs}   # matches
    nxt = D + timedelta(days=1)
    clock.t = at(nxt, 8, 0)
    feed2 = FakeFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    await _runner(clock, feed2, alp).recover_stale(nxt)
    s = await store.get_session(KEY, D)
    assert s["status"] == "error" and s["realized_pnl"] is None


@pytest.mark.asyncio
async def test_real_port_open_orders_uses_the_terminal_filter(monkeypatch):
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    rows = [{"id": i, "status": st} for i, st in enumerate(
        ["new", "filled", "pending_cancel", "canceled", "stopped", "suspended", "",
         "rejected", "partially_filled"])]

    async def app_orders(status="all", **_):
        return rows
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    got = [o["status"] for o in await AlpacaPort(KEY).open_orders()]
    assert got == ["new", "pending_cancel", "stopped", "suspended", "", "partially_filled"]


def _flaky_positions(alp, clock, fails):
    """Alpaca's position read fails ``fails`` times at/after the close (then works)."""
    real = alp.positions
    left = {"n": fails}

    async def positions(**kw):
        if clock.now() >= at(D, 16, 0) and left["n"]:
            left["n"] -= 1
            raise RuntimeError("ConnectError blip")
        return await real(**kw)
    alp.positions = positions


@pytest.mark.asyncio
async def test_a_read_blip_at_the_close_is_retried_and_never_halts():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    _flaky_positions(alp, clock, fails=1)
    s = await _runner(clock, feed, alp).run_session(D)
    assert s["status"] == "settled" and s["reconciliation"]["ok"], s["reconciliation"]
    assert not await store.halt_reason(key=KEY)


@pytest.mark.asyncio
async def test_alpaca_unreadable_at_the_close_alerts_only_and_the_next_entry_goes_ahead():
    """User decision (2026-12-09): if the day's fills still can't be read after the
    retries, alert with an accurate message and do NOT halt (the halt is only for a
    confirmed stray fill)."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    _flaky_positions(alp, clock, fails=4)                # the check and all 3 retries fail
    alerts = []
    s = await _runner(clock, feed, alp, alerts=alerts).run_session(D)
    assert s["status"] == "settled" and not s["reconciliation"]["ok"]
    assert not await store.halt_reason(key=KEY) and "halt" not in s["reconciliation"]
    unverified = [m for k, m in alerts if k == "xsp_fly_recon_unverified"]
    assert len(unverified) == 1
    assert "couldn't verify the day's fills: Alpaca ledger unreadable" in unverified[0]
    assert not [m for _, m in alerts if "never booked" in m]
    assert not [k for k, _ in alerts if k == "xsp_fly_recon"]   # not called a mismatch
    d2 = D + timedelta(days=1)                            # the next entry goes ahead
    clock.t = at(d2, 9, 0)
    s2 = await _runner(clock, feed, alp).run_session(d2)    # same fake broker and feed
    assert s2["status"] == "settled" and s2["contracts"] >= 1


@pytest.mark.asyncio
async def test_on_a_half_day_the_entry_chase_stops_at_1230():
    """ADR-0018 (CODE REVIEWER #137): the resting entry order is cancelled and the day
    ends unfilled at the 12:30 cutoff (close - 30 min), not at the 13:00 close."""
    from datetime import date
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = FakeAlpaca(feed)
    alp.open_polls = 10 ** 6                                   # never fills
    s = await make(clock, feed, PA, executor=ex_for(clock, feed, alp)).run_session(d)
    assert s["status"] == "skipped", s["reason"]
    assert "12:30 ET entry cutoff" in (s["reason"] or ""), s["reason"]
    assert clock.now() <= at(d, 12, 31)
    combos = [o for o in alp.orders.values() if o["body"].get("order_class") == "mleg"]
    assert combos and all(o["status"] == "canceled" for o in combos)


def test_the_cutoff_setting_flows_from_settings_and_is_validated():
    from app.config import Settings
    from app.strategies.iron_fly.params import IronFlyParams
    p = IronFlyParams.for_xsp(Settings(xsp_fly_entry_fill_cutoff_before_close=45.0,
                                       xsp_fly_min_minutes_to_close=90.0))
    assert (p.entry_fill_cutoff_before_close, p.min_minutes_to_close) == (45.0, 90.0)
    assert IronFlyParams(entry_fill_cutoff_before_close=195.0).validate()    # 09:45 on 12-24
    assert not IronFlyParams(entry_fill_cutoff_before_close=180.0).validate()
