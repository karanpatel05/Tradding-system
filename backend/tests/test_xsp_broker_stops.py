"""XSP iron fly broker-side stops: the SPY broker stop (one Alpaca buy_to_close
STOP-LIMIT DAY order per short leg, triggered ~$0.10 below the 1.5x stop, limit at the
stop + max($0.30, 10%), read back every 5 s, stub-quote pause, restart re-adoption,
backstop take-over) on XSP, with two XSP differences:

- every broker-stop price is on XSP's tick ($0.01 under $3.00, $0.05 from $3.00); the
  trigger rounds down, the limit never exceeds the stop-close cap on a nickel;
- a skipped, gapped or rejected stop is closed by the app with its capped, stepped
  LIMIT, never a market order, whatever XSP_FLY_STOP_CLOSE_MARKET says.

Fake Alpaca (tests/fly_fakes.py), simulated clock, XSP sim feed (tests/test_xsp_fly_sim.py).

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_xbs.db ../.venv/bin/python -m pytest tests/test_xsp_broker_stops.py
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import pytest_asyncio

from app.broker import alpaca_client as ac
from app.broker import ledger, orders
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.alpaca_executor import option_tick
from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import TestExec
from tests.test_iron_fly_alpaca import _crash_at
from tests.test_iron_fly_kill_switch import SC, SP, broker  # noqa: F401 - fixture
from tests.test_iron_fly_sim import SimClock, at, flat, ramp
from tests.test_xsp_fly_sim import D, KEY, P, XspFeed, _clean, make

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

REAL_CANCEL_APP_ORDERS = orders._cancel_app_orders     # the kill-switch fixture stubs it
STOP_TYPES = ("stop", "stop_limit")
# The fields for_xsp takes from the XSP_FLY_* settings that decide what a session does
# with its stops; everything else is pinned to the sim params P.
_STOP_FIELDS = ("broker_stops", "broker_stop_offset", "stop_mult", "stop_trigger",
                "close_before_settlement")


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()

    async def never(*a, **kw):           # XSP is cash-settled: never broker expiry evidence
        raise AssertionError("XSP read broker expiry evidence")
    from app.strategies.iron_fly import expiry_evidence
    monkeypatch.setattr(expiry_evidence, "reconcile_expiry", never)
    await _clean()
    yield
    await _clean()


def live_params(monkeypatch, *, broker_stops=True) -> IronFlyParams:
    """The XSP params the live strategy would build (``for_xsp``) from these settings,
    with the sim's timing/sizing knobs. (The SPY-only XSP_FLY_STOP_CLOSE_MARKET setting
    and the market stop close went with the SPY fly, ADR-0013.)"""
    from app.config import get_settings
    st = get_settings()
    monkeypatch.setattr(st, "xsp_fly_broker_stops", broker_stops)
    monkeypatch.setattr(st, "xsp_fly_broker_stop_offset", 0.10)
    live = IronFlyParams.for_xsp(st)
    assert live.ticker == "XSP" and not hasattr(live, "stop_close_market")
    assert live.broker_stops is broker_stops
    return replace(P, **{f: getattr(live, f) for f in _STOP_FIELDS})


def _leg(s, role):
    return next(l for l in s["legs"] if l["role"] == role)


def _stops(alp):
    return [b for b in alp.bodies if b.get("type") in STOP_TYPES]


def _app_closes(alp):
    return [b for b in alp.bodies if b.get("position_intent") == "buy_to_close"
            and b.get("type") not in STOP_TYPES]


def _on_tick(px: float) -> bool:
    t = option_tick(px, "XSP")
    return abs(round(px / t) * t - px) < 1e-6


def _cap(level: float) -> float:
    return level + max(0.30, 0.10 * level)


def _setup(clock, path):
    feed = XspFeed(clock, path)
    ex = TestExec(feed, clock)
    return feed, ex, fly_fakes.CURRENT


async def _run_to(clock, task, until):
    """Run the session to ``until`` and park it there (SimClock.hold_at) until the test
    awaits it or runs it on: the test may then set up quotes or broker state without the
    runner racing past them during real I/O."""
    clock.hold_at(until)
    while clock.now() < until and not task.done():
        await asyncio.sleep(0)


# --- prices on the XSP tick ---------------------------------------------------------
@pytest.mark.parametrize("level, want", [
    (3.39, (3.25, 3.70)),      # 3.29 down a nickel; 3.729 cap -> 3.70 (never 3.75)
    (2.40, (2.30, 2.70)),      # under $3: pennies
    (2.98, (2.88, 3.25)),      # straddles $3: penny trigger, nickel limit under the 3.278 cap
    (3.12, (3.00, 3.40)),      # 3.02 -> 3.00; 3.432 -> 3.40
    (4.12, (4.00, 4.50)),      # 4.02 -> 4.00; 4.532 -> 4.50 (4.55 would be over the cap)
    (2.65, (2.55, 2.95)),      # both pennies
])
def test_xsp_broker_stop_prices_sit_on_the_tick_and_under_the_cap(level, want):
    clock = SimClock(at(D, 10, 0))
    runner = make(clock, XspFeed(clock, flat()), replace(P, broker_stops=True))
    trigger, limit = runner._broker_stop_prices({"stop_level": level})
    assert (trigger, limit) == pytest.approx(want)


def test_every_xsp_broker_stop_price_is_valid_for_alpaca():
    clock = SimClock(at(D, 10, 0))
    runner = make(clock, XspFeed(clock, flat()), replace(P, broker_stops=True))
    for cents in range(50, 1500):
        level = cents / 100 + 0.0037           # unrounded 1.5x levels
        trigger, limit = runner._broker_stop_prices({"stop_level": level})
        assert _on_tick(trigger) and _on_tick(limit), (level, trigger, limit)
        assert trigger <= level - 0.10 + 1e-9 and trigger > level - 0.10 - 0.05 - 1e-9
        assert limit >= trigger
        if option_tick(_cap(level), "XSP") == 0.05:
            assert limit <= _cap(level) + 1e-9, (level, limit)          # never over the cap
        else:   # a sub-$3 cap rounds up a penny, like the app's own stop close (2.9937 -> 3.00)
            assert limit < _cap(level) + 0.01, (level, limit)


@pytest.mark.asyncio
async def test_place_stop_refuses_an_off_tick_xsp_body_as_a_rejection():
    """Belt and braces: an XSP price off its tick is never sent (Alpaca would reject it);
    it comes back "rejected", which hands the leg to the app's stop, never "unknown"."""
    clock = SimClock(at(D, 10, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    await feed.contracts("XSP", D)
    leg = {"role": "short_call", "symbol": feed.sym(D, "C", 600),
           "occ": fly_fakes.occ_for(D, "C", 600, "XSP"), "action": "SELL"}
    res = await ex.place_stop(leg, 1, 3.29, 3.70)
    assert res.status == "rejected" and "tick" in res.detail and alp.bodies == []
    res = await ex.place_stop(leg, 1, 3.25, 3.73)
    assert res.status == "rejected" and alp.bodies == []
    res = await ex.place_stop(leg, 1, 3.25, 3.70)
    assert res.status == "placed"
    (body,) = alp.bodies
    assert (body["type"], body["stop_price"], body["limit_price"]) == ("stop_limit", "3.25", "3.70")
    assert body["symbol"].startswith("XSP")


# --- the live session --------------------------------------------------------------
@pytest.mark.asyncio
async def test_stops_are_placed_on_the_xsp_tick_right_after_the_entry(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D)
    stops = _stops(alp)
    assert len(stops) == 2
    for role in ("short_call", "short_put"):
        leg = _leg(s, role)
        bs = leg["broker_stop"]
        assert bs["status"] in ("working", "expired", "filled") or s["status"] == "settled"
        assert _on_tick(bs["stop_price"]) and _on_tick(bs["limit_price"])
        assert bs["stop_price"] <= leg["stop_level"] - 0.10 + 1e-9
        assert bs["limit_price"] <= _cap(leg["stop_level"]) + 0.01
        body = next(b for b in stops if b["symbol"] == leg["occ"].replace(" ", ""))
        assert (body["type"], body["stop_price"], body["limit_price"]) == (
            "stop_limit", f"{bs['stop_price']:.2f}", f"{bs['limit_price']:.2f}")
        assert (body["side"], body["position_intent"], body["time_in_force"], body["qty"]) == (
            "buy", "buy_to_close", "day", str(leg["qty"]))
    first_stop = alp.bodies.index(stops[0])
    combo = max(i for i, b in enumerate(alp.bodies[:first_stop]) if b.get("order_class") == "mleg")
    assert alp.orders[f"o{combo + 1}"]["status"] == "filled" and first_stop == combo + 1


@pytest.mark.asyncio
async def test_broker_stop_fill_closes_the_leg_with_no_app_close(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5))
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    assert _app_closes(alp) == []
    fills = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert len(fills) == 1 and fills[0]["order_id"] == sc["broker_stop"]["order_id"]
    assert sc["exit_price"] >= sc["broker_stop"]["stop_price"] - 1e-9
    assert sc["exit_price"] <= sc["broker_stop"]["limit_price"] + 1e-9
    assert s["status"] == "settled" and s["reconciliation"]["ok"]


@pytest.mark.asyncio
async def test_rejected_stop_hands_over_to_the_capped_limit_never_a_market_order(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5))
    alp.reject_stops = "stop orders are not supported for this contract"
    alerts = []
    s = await make(clock, feed, live_params(monkeypatch), executor=ex,
                   alerts=alerts).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["broker_stop"]["status"] == "rejected"
    assert any(k == "xsp_fly_broker_stop" for k, _ in alerts)
    assert sc["status"] == "stopped"
    closes = _app_closes(alp)
    assert closes and all(b["type"] == "limit" and "limit_price" in b for b in closes)
    assert not [b for b in alp.bodies if b.get("type") == "market"]
    assert all(_on_tick(float(b["limit_price"])) for b in closes)


@pytest.mark.asyncio
async def test_stop_rejected_after_acceptance_hands_over_too(monkeypatch):
    """Alpaca can accept the POST and reject the order a moment later: the 5 s read-back
    sees it, alerts, and the app's own stop (capped limit) protects the leg."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, ramp(at(D, 10, 30), at(D, 11, 30), 600.0, 603.5))
    real = alp.submit

    async def reject_later(body, intent, qty):
        out = await real(body, intent, qty)
        if body.get("type") in STOP_TYPES and out.get("order_id"):
            alp.orders[out["order_id"]]["status"] = "rejected"
        return out
    alp.submit = reject_later
    alerts = []
    s = await make(clock, feed, live_params(monkeypatch), executor=ex,
                   alerts=alerts).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["broker_stop"]["status"] == "rejected"
    assert any(k == "xsp_fly_broker_stop" and "rejected" in m for k, m in alerts)
    assert sc["status"] == "stopped"
    assert _app_closes(alp) and all(b["type"] == "limit" for b in _app_closes(alp))
    assert not [b for b in alp.bodies if b.get("type") == "market"]


@pytest.mark.asyncio
async def test_gap_past_the_limit_closes_with_the_capped_limit_never_a_market_order(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, lambda t: 600.0 if t < at(D, 10, 0) else 607.0)
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D)
    sc = _leg(s, "short_call")
    bs = sc["broker_stop"]
    assert bs["status"] == "canceled"                       # triggered, never filled past its limit
    assert alp.orders[bs["order_id"]].get("triggered") is True
    assert sc["status"] == "stopped" and sc["exit_price"] > bs["limit_price"]
    closes = _app_closes(alp)
    assert closes and all(b["type"] == "limit" for b in closes)
    assert not [b for b in alp.bodies if b.get("type") == "market"]
    # The broker stop was cancelled (confirmed) before the app's first close went out.
    assert alp.bodies.index(closes[0]) > int(bs["order_id"][1:]) - 1
    assert alp.orders[bs["order_id"]]["status"] == "canceled"
    fills = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in fills) == sc["qty"]
    assert all(f["order_id"] != bs["order_id"] for f in fills)
    assert (datetime.fromisoformat(sc["stop_triggered_at"]) - at(D, 10, 0)).total_seconds() <= 4.0


@pytest.mark.asyncio
async def test_stubby_quote_near_the_trigger_pauses_then_resumes_the_stop(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = live_params(monkeypatch)
    # The guard reads the XSP params' own quote thresholds.
    assert (params.stop_max_spread_abs, params.stop_max_spread_pct) == (0.50, 0.25)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex).run_session(D))
    await _run_to(clock, task, at(D, 9, 50))
    sc = _leg(await store.get_session(KEY, D), "short_call")
    trigger, sym, first_id = sc["broker_stop"]["stop_price"], sc["symbol"], sc["broker_stop"]["order_id"]
    # A one-sided XSP book just under the trigger for five minutes, then normal again.
    feed.overrides[sym] = (lambda t: (0.0, round(trigger * 0.95, 2))
                           if at(D, 10, 0) <= t < at(D, 10, 5) else None)
    s = await task
    sc = _leg(s, "short_call")
    assert alp.orders[first_id]["status"] == "canceled"
    assert any(h.get("status") == "paused" and "one-sided" in (h.get("pause_reason") or "")
               for h in sc["broker_stop"]["history"])
    assert sc["broker_stop"]["order_id"] != first_id
    resumed = alp.orders[sc["broker_stop"]["order_id"]]["body"]
    assert (resumed["stop_price"], resumed["limit_price"]) == (
        f"{trigger:.2f}", f"{sc['broker_stop']['limit_price']:.2f}")
    assert len(_stops(alp)) == 3
    assert not any(f["role"] == "short_call" and f["kind"] == "stop" for f in s["fills"])


@pytest.mark.asyncio
async def test_wide_xsp_quote_pauses_by_the_xsp_spread_threshold(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    runner = make(clock, feed, live_params(monkeypatch), executor=ex)
    leg = {"stop_level": 3.39, "broker_stop": {"stop_price": 3.25}}
    Q = type("Q", (), {})

    def q(bid, ask):
        x = Q()
        x.bid, x.ask = bid, ask
        return x
    assert runner._stub_quote(q(3.00, 3.20), leg) is None                 # sane
    assert "wide" in runner._stub_quote(q(2.50, 3.30), leg)               # 0.80 > max(0.50, 25%)
    assert "one-sided" in runner._stub_quote(q(0.0, 3.10), leg)
    assert runner._stub_quote(q(0.0, 2.00), leg) is None                  # far from the trigger
    assert runner._stub_quote(None, leg) is None                          # blind: keep the stop


# --- flattens and the kill switch cancel the broker stops first ----------------------
@pytest.mark.asyncio
async def test_pre_close_flatten_cancels_the_xsp_stops_first(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.4))
    params = replace(live_params(monkeypatch), close_before_settlement=True)
    s = await make(clock, feed, params, executor=ex).run_session(D)
    for role in ("short_call", "short_put"):
        leg = _leg(s, role)
        oid = leg["broker_stop"]["order_id"]
        assert leg["broker_stop"]["status"] == "canceled" and leg["status"] == "closed"
        assert alp.orders[oid]["status"] == "canceled"
        close = next(i for i, b in enumerate(alp.bodies)
                     if b.get("position_intent") == "buy_to_close"
                     and b.get("type") not in STOP_TYPES and b["symbol"] == leg["occ"].replace(" ", ""))
        assert close > int(oid[1:]) - 1
    assert not [b for b in alp.bodies if b.get("type") == "market"]


@pytest.mark.asyncio
async def test_daily_loss_flatten_cancels_the_xsp_stops_first(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    feed.overrides[feed.sym(D, "C", 600)] = lambda t: (14.8, 15.0) if t >= at(D, 10) else None
    params = replace(live_params(monkeypatch), flatten_on_daily_loss=True)
    s = await make(clock, feed, params, executor=ex).run_session(D)
    assert s["daily_loss_breached"]
    sp = _leg(s, "short_put")
    assert sp["exit_reason"] == "daily_loss" and sp["broker_stop"]["status"] == "canceled"
    oid = sp["broker_stop"]["order_id"]
    assert alp.orders[oid]["status"] == "canceled"
    close = next(i for i, b in enumerate(alp.bodies)
                 if b.get("position_intent") == "buy_to_close" and b.get("type") not in STOP_TYPES
                 and b["symbol"] == sp["occ"].replace(" ", ""))
    assert close > int(oid[1:]) - 1
    assert _leg(s, "short_call")["status"] in ("stopped", "closed")
    assert not [o for o in alp.orders.values()
                if o["body"].get("type") in STOP_TYPES and o["status"] == "new"]
    assert not [b for b in alp.bodies if b.get("type") == "market"]


@pytest.mark.asyncio
async def test_kill_switch_cancels_a_resting_xsp_broker_stop_before_any_close(broker, monkeypatch):
    stop = {"id": "bs1", "client_order_id": "tsys-bs1", "status": "new", "symbol": SC,
            "order_class": "simple", "type": "stop_limit", "side": "buy", "legs": []}
    events = []

    async def app_orders(status="all", **_):
        return [stop]
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    inner_request, inner_submit = ac.request, orders.submit_option_order

    async def request(method, path, **kw):
        if path.endswith("/bs1"):
            if method == "DELETE":
                events.append("cancel stop")
                stop["status"] = "canceled"
            return dict(stop)
        return await inner_request(method, path, **kw)

    async def submit(symbol, *a, **k):
        events.append(f"close {symbol}")
        return await inner_submit(symbol, *a, **k)
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(orders, "submit_option_order", submit)
    monkeypatch.setattr(orders, "_cancel_app_orders", REAL_CANCEL_APP_ORDERS)
    out = await orders.flatten_all()
    assert events[0] == "cancel stop" and f"close {SC}" in events
    assert "cancelled 1 resting order" in out and broker.held == {}


@pytest.mark.asyncio
async def test_kill_switch_holds_a_short_whose_xsp_stop_will_not_cancel(broker, monkeypatch):
    stop = {"id": "bs1", "client_order_id": "tsys-bs1", "status": "new", "symbol": SC,
            "order_class": "simple", "type": "stop_limit", "side": "buy", "legs": []}

    async def app_orders(status="all", **_):
        return [stop]
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    inner_request = ac.request

    async def request(method, path, **kw):
        if path.endswith("/bs1"):
            return dict(stop)                  # the DELETE "succeeds" but the stop stays
        return await inner_request(method, path, **kw)
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(orders, "_cancel_app_orders", REAL_CANCEL_APP_ORDERS)
    with pytest.raises(RuntimeError, match="Flatten incomplete"):
        await orders.flatten_all()
    assert SC in broker.held                                  # never closed on top of it
    assert not [b for b in broker.limit_bodies if b["symbol"] == SC]


# --- restarts ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_restart_re_adopts_the_xsp_stops_and_books_a_fill_while_down(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 12, 30), 600.0, 603.5)
    feed, ex, alp = _setup(clock, path)
    params = live_params(monkeypatch)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    ids = {r: _leg(mid, r)["broker_stop"]["order_id"] for r in ("short_call", "short_put")}
    n_stops = len(_stops(alp))
    sc0 = _leg(mid, "short_call")
    probe = XspFeed(SimClock(at(D, 12, 0)), path)
    await probe.contracts("XSP", D)
    while probe.quote(sc0["symbol"]).ask < sc0["broker_stop"]["stop_price"]:
        probe.clock.t += timedelta(seconds=1)
    assert probe.quote(sc0["symbol"]).ask <= sc0["broker_stop"]["limit_price"]
    clock.t = probe.clock.t
    await alp.get_order(ids["short_call"])                   # Alpaca fills it while down
    assert alp.orders[ids["short_call"]]["status"] == "filled"
    clock.t = at(D, 12, 45)
    feed2 = XspFeed(clock, path)
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] != "error", s.get("reason")
    assert len(_stops(alp)) == n_stops                        # re-adopted, none re-placed
    assert _leg(s, "short_put")["broker_stop"]["order_id"] == ids["short_put"]
    assert alp.orders[ids["short_put"]]["status"] in ("new", "filled")
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    assert _app_closes(alp) == []


@pytest.mark.asyncio
async def test_restart_places_missing_stops_for_an_open_xsp_session(monkeypatch):
    """An XSP fly opened without broker stops (e.g. before this change was deployed) gets
    them on the next start, once the restart check has passed; a further restart
    re-adopts them instead of placing more."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    await _crash_at(make(clock, feed, live_params(monkeypatch, broker_stops=False),
                         executor=ex).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open" and _stops(alp) == []
    assert not any(l.get("broker_stop") for l in mid["legs"])
    params = live_params(monkeypatch)
    for restart_at in (at(D, 11, 5), at(D, 11, 10)):
        clock.t = restart_at
        task = asyncio.ensure_future(make(clock, feed, params, executor=TestExec(feed, clock))
                                     .run_session(D))
        await _run_to(clock, task, restart_at + timedelta(minutes=1))
        assert not task.done()
        s = await store.get_session(KEY, D)
        assert s["status"] == "open", s.get("reason")
        stops = _stops(alp)
        assert len(stops) == 2                                     # one per short, ever
        for role in ("short_call", "short_put"):
            leg = _leg(s, role)
            assert leg["broker_stop"]["status"] == "working"
            assert alp.orders[leg["broker_stop"]["order_id"]]["status"] == "new"
            assert _on_tick(leg["broker_stop"]["stop_price"])
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_restart_cancels_an_unrecorded_stop_and_leaves_one_per_short(monkeypatch):
    """A crash between Alpaca accepting a stop and the session saving it leaves an orphan
    stop. The restart check cancels it before the missing stop is placed again, so a
    short never has two stops resting (at 10 flies that could buy back 20)."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    await _crash_at(make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D),
                    clock, at(D, 11, 0))
    s = await store.get_session(KEY, D)
    orphan = _leg(s, "short_call")["broker_stop"]["order_id"]
    _leg(s, "short_call").pop("broker_stop")                   # the save never happened
    await store.save(s)
    clock.t = at(D, 11, 5)
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch),
                                      executor=TestExec(feed, clock)).run_session(D))
    await _run_to(clock, task, at(D, 11, 6))
    s = await store.get_session(KEY, D)
    assert s["status"] == "open", s.get("reason")
    assert alp.orders[orphan]["status"] == "canceled"
    resting = [o for o in alp.orders.values()
               if o["body"].get("type") in STOP_TYPES and o["status"] == "new"]
    assert sorted(o["body"]["symbol"] for o in resting) == sorted(
        _leg(s, r)["occ"].replace(" ", "") for r in ("short_call", "short_put"))
    assert _leg(s, "short_call")["broker_stop"]["order_id"] != orphan
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# --- settings ----------------------------------------------------------------------
def test_for_xsp_takes_broker_stops_from_the_settings_and_never_a_market_close(monkeypatch):
    from app.config import get_settings
    st = get_settings()
    assert st.xsp_fly_broker_stops is True                    # on by default
    assert not hasattr(st, "xsp_fly_stop_close_market")       # removed with SPY (ADR-0013)
    for bs in (True, False):
        monkeypatch.setattr(st, "xsp_fly_broker_stops", bs)
        p = IronFlyParams.for_xsp(st)
        assert p.broker_stops is bs and p.stop_close_at_mid is True


@pytest.mark.asyncio
async def test_settings_off_means_no_broker_stops(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5))
    s = await make(clock, feed, live_params(monkeypatch, broker_stops=False),
                   executor=ex).run_session(D)
    assert _stops(alp) == []
    assert not any(l.get("broker_stop") for l in s["legs"])
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped"                          # the app's own stop
    assert all(b["type"] == "limit" for b in _app_closes(alp))


@pytest.mark.asyncio
async def test_replays_never_place_broker_stops(monkeypatch):
    """The option-print replay runs the live runner on a backtest port: even handed the
    live XSP params, it keeps broker stops off (and never a market stop close)."""
    from app.strategies.iron_fly import backtest
    from app.strategies.iron_fly import runner as runner_mod
    seen = []
    real_init = runner_mod.IronFlyRunner.__init__

    def capture(self, key, params, *a, **k):
        seen.append(params)
        real_init(self, key, params, *a, **k)

    async def no_session(self, d, **kw):
        return None
    monkeypatch.setattr(runner_mod.IronFlyRunner, "__init__", capture)
    monkeypatch.setattr(runner_mod.IronFlyRunner, "run_session", no_session)
    monkeypatch.setattr(backtest, "TradePrintFeed",
                        lambda *a, **k: XspFeed(SimClock(at(D, 9)), flat()))
    params = live_params(monkeypatch)
    assert params.broker_stops is True
    await backtest.replay([{"date": D.isoformat()}], backtest.BarSeries([], 5), params,
                          minutes=5, width=0.05)
    assert seen and all(p.broker_stops is False for p in seen)


# --- how a real Alpaca refusal of an XSP stop is classified -------------------------
@pytest.mark.parametrize("status, want", [
    (422, "rejected"),       # e.g. invalid price increment / order type not allowed
    (403, "rejected"),       # e.g. not permitted for index options
    (400, "rejected"),
    (503, "unknown"),        # may have landed: looked up by its ref, never a halt
    (None, "unknown"),       # transport error (no HTTP status)
])
@pytest.mark.asyncio
async def test_alpaca_refusal_of_an_xsp_stop_maps_to_rejected_not_unknown(monkeypatch, status, want):
    """Through the real order path (submit_option_order -> _transmit) a 4xx from Alpaca
    on the stop-limit POST is a plain rejection, which the executor reports as
    "rejected" (the runner alerts and its own stop keeps the leg). Only a 5xx / transport
    error is "unknown" (the order may rest): it carries its client ref so the runner can
    look it up, and never halts."""
    from app.broker.alpaca_client import AlpacaError
    from app.config import get_settings
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(st, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(st, "enable_live_orders", True)
    posts = []

    async def request(method, path, **kw):
        if method == "POST":
            posts.append(kw["json"])
            if status is None:
                import httpx
                raise httpx.ConnectError("connection reset")
            raise AlpacaError(status, "invalid stop order for XSP")
        raise AlpacaError(404, "not found")                  # by-ref lookups find nothing

    async def intent(*a, **k):
        return "ref1"
    import app.engine.order_store as order_store
    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(order_store, "record_intent", intent)

    class Port:                                              # AlpacaPort.submit's single-leg branch
        async def submit(self, body, intent, qty):
            return await orders.submit_option_order(
                body["symbol"], body["side"], int(qty), limit_price=float(body["limit_price"]),
                position_intent=body["position_intent"], strategy_key=KEY, reason=intent,
                order_type=body["type"], stop_price=float(body["stop_price"]))

        async def find_by_ref(self, ref):
            return "missing", None
    clock = SimClock(at(D, 10, 0))
    feed = XspFeed(clock, flat(600.0))
    ex = AlpacaFlyExecutor(Port(), feed, clock, window=2.0, step=0.5, cancel_wait=2.0,
                           lookup_wait=0.0)
    leg = {"role": "short_call", "symbol": feed.sym(D, "C", 600),
           "occ": fly_fakes.occ_for(D, "C", 600, "XSP"), "action": "SELL"}
    res = await ex.place_stop(leg, 10, 3.25, 3.70)
    assert res.status == want, res.detail
    assert res.ref == ("ref1" if want == "unknown" else "")     # kept to look it up later
    (body,) = posts
    assert (body["type"], body["stop_price"], body["limit_price"]) == ("stop_limit", "3.25", "3.7")
    assert body["symbol"].startswith("XSP") and body["client_order_id"] == "tsys-ref1"


# --- an unknown stop placement never halts -----------------------------------------
def unknown_stops(alp, *, n=1, land=True, lag=0, detail="Alpaca HTTP 503 (Service "
                  "Unavailable); order state unknown"):
    """The first ``n`` stop POSTs come back unknown (5xx / transport error). ``land``:
    the order really reached Alpaca. ``lag``: lookups by its client id that miss first
    (an int, or "never")."""
    real_submit, real_find = alp.submit, alp.find_by_ref
    state = {"left": n, "refs": {}}

    async def submit(body, intent, qty):
        if body.get("type") in STOP_TYPES and state["left"] > 0:
            state["left"] -= 1
            if land:
                ref = (await real_submit(body, intent, qty))["ref"]
            else:
                ref = f"lost{len(state['refs'])}"
                alp.bodies.append(body)
            state["refs"][ref] = lag
            return {"transmitted": False, "unknown_state": True, "ref": ref, "detail": detail}
        return await real_submit(body, intent, qty)

    async def find(ref):
        left = state["refs"].get(ref, 0)
        if left == "never":
            return "missing", None
        if left > 0:
            state["refs"][ref] = left - 1
            return "missing", None
        return await real_find(ref)
    alp.submit, alp.find_by_ref = submit, find
    return state


async def _until_unknown(clock, task, st, limit):
    """Run until the unknown stop POST has gone out (its ref is known), then park the
    runner at its next sleep (SimClock.hold_at) until the test awaits it or runs it on."""
    clock.hold_at(limit)
    while not st["refs"] and clock.now() < limit and not task.done():
        await asyncio.sleep(0)
    clock.hold_at(clock.now())
    assert st["refs"], "no unknown stop placement happened"


def _resting_stops(alp, symbol=None):
    return [oid for oid, o in alp.orders.items() if o["body"].get("type") in STOP_TYPES
            and o["status"] in ("new", "partially_filled")
            and (symbol is None or o["body"]["symbol"] == symbol)]


@pytest.mark.asyncio
async def test_unknown_placement_that_landed_is_adopted_without_a_halt_or_duplicate(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag=2)
    alerts = []
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex,
                                      alerts=alerts).run_session(D))
    await _run_to(clock, task, at(D, 10, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open" and not await store.halt_reason(key=KEY)
    (ref,) = st["refs"]
    leg = next(l for l in mid["legs"] if (l.get("broker_stop") or {}).get("ref") == ref)
    bs = leg["broker_stop"]
    assert bs["status"] == "working" and bs["order_id"] == ref and bs["adopted"]
    assert (datetime.fromisoformat(bs["adopted"]) - datetime.fromisoformat(bs["placed_at"])
            ).total_seconds() <= 10.0                   # found within the lookup window
    assert len(_stops(alp)) == 2 and len(_resting_stops(alp)) == 2   # no duplicate
    assert len(_resting_stops(alp, leg["occ"].replace(" ", ""))) == 1
    assert sum(1 for k, _ in alerts if k == "xsp_fly_broker_stop") == 1
    s = await task
    assert s["status"] == "settled" and s["reconciliation"]["ok"]


@pytest.mark.parametrize("detail", [
    "Alpaca HTTP 503 (Service Unavailable); order state unknown, ref x",
    "Alpaca request failed (ConnectError); order state unknown, ref x",     # transport
])
@pytest.mark.asyncio
async def test_unknown_placement_that_never_landed_is_re_placed_with_a_new_ref(monkeypatch, detail):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, land=False, detail=detail)
    alerts = []
    params = live_params(monkeypatch)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex,
                                      alerts=alerts).run_session(D))
    await _until_unknown(clock, task, st, at(D, 9, 50))
    (ref,) = st["refs"]
    while True:                         # the runner has recorded the unknown stop
        mid = await store.get_session(KEY, D)
        if any((l.get("broker_stop") or {}).get("ref") == ref for l in mid["legs"]):
            break
        await asyncio.sleep(0)
    leg = next(l for l in mid["legs"] if (l.get("broker_stop") or {}).get("ref") == ref)
    role, sym = leg["role"], leg["occ"].replace(" ", "")
    # Stops are placed right at the entry fill, so this may still read "entering".
    assert leg["broker_stop"]["status"] == "unresolved" and mid["status"] in ("entering", "open")
    assert _resting_stops(alp, sym) == []               # the app's own stop has the leg
    await _run_to(clock, task, at(D, 10, 0))
    mid = await store.get_session(KEY, D)
    bs = _leg(mid, role)["broker_stop"]
    assert mid["status"] == "open" and not await store.halt_reason(key=KEY)
    assert bs["status"] == "working" and bs["order_id"] != ref       # a new client id
    assert any(h.get("ref") == ref and h.get("status") == "unresolved" for h in bs["history"])
    # Re-placed only after the retry wait (the unknown POST went out at the entry).
    assert (datetime.fromisoformat(bs["placed_at"]) - mid["entry_time"]).total_seconds() \
        >= params.broker_stop_retry_seconds - 1
    assert _resting_stops(alp, sym) == [bs["order_id"]]             # exactly one
    assert len(_resting_stops(alp)) == 2
    assert sum(1 for k, _ in alerts if k == "xsp_fly_broker_stop") == 1
    s = await task
    assert s["status"] == "settled"


async def _finish(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _stray(sym):
    """A resting app buy on the short that is NOT its broker stop (far below market)."""
    return {"symbol": sym, "qty": "1", "side": "buy", "type": "limit", "limit_price": "0.05",
            "time_in_force": "day", "position_intent": "buy_to_close"}


async def _unresolved_leg(clock, task, st):
    await _until_unknown(clock, task, st, at(D, 9, 50))
    (ref,) = st["refs"]
    while True:
        mid = await store.get_session(KEY, D)
        leg = next((l for l in mid["legs"] if (l.get("broker_stop") or {}).get("ref") == ref), None)
        if leg is not None:
            return ref, leg
        await asyncio.sleep(0)


def _cross_stop_later(feed, leg, at_t):
    """Quotes just under the stop level (over the broker trigger) until ``at_t``, then
    over the stop level: a hidden broker stop can fill first, then the app's stop fires."""
    lvl = float(leg["stop_level"])
    feed.overrides[leg["symbol"]] = (lambda t: (round(lvl - 0.12, 2), round(lvl - 0.05, 2))
                                     if t < at_t else (round(lvl + 0.05, 2), round(lvl + 0.15, 2)))


@pytest.mark.asyncio
async def test_hidden_stop_found_in_the_leg_orders_is_adopted_by_its_body(monkeypatch):
    """The stop POST landed but its client id lookup never finds it: at the retry the
    app's open orders on the short show exactly one order matching the stop's body, so
    it is adopted by id (never a second stop). It then fills as the broker stop."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    await _run_to(clock, task, at(D, 10, 0))
    leg = _leg(await store.get_session(KEY, D), leg["role"])
    sym = leg["occ"].replace(" ", "")
    assert leg["broker_stop"]["status"] == "working" and leg["broker_stop"]["order_id"] == ref
    assert _resting_stops(alp, sym) == [ref] and len(_stops(alp)) == 2
    _cross_stop_later(feed, leg, at(D, 10, 10))
    s = await task
    leg = _leg(s, leg["role"])
    assert s["status"] == "settled" and s["reconciliation"]["ok"]
    assert leg["status"] == "stopped" and leg["broker_stop"]["status"] == "filled"
    assert [b for b in _app_closes(alp) if b["symbol"] == sym] == []
    assert (await alp.positions()).get(sym, 0) == 0


@pytest.mark.asyncio
async def test_hidden_stop_fills_first_and_the_app_never_closes_it_again(monkeypatch):
    """Reviewer probe 1. The unknown stop landed, the lookup never finds it, and it
    FILLS at Alpaca (its trigger sits under the stop level) while still unresolved. When
    the app's own stop then fires, Alpaca's position shows the short already bought back:
    the fill is booked from the leg's orders and no second close is sent."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    params = replace(live_params(monkeypatch), broker_stop_retry_seconds=3600.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex).run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    await _run_to(clock, task, at(D, 10, 0))
    sym = leg["occ"].replace(" ", "")
    assert _leg(await store.get_session(KEY, D), leg["role"])["broker_stop"]["status"] == "unresolved"
    _cross_stop_later(feed, leg, at(D, 10, 10))
    await _run_to(clock, task, at(D, 10, 2))
    await alp.get_order(ref)                         # Alpaca triggers and fills it
    assert alp.orders[ref]["status"] == "filled"
    s = await task
    leg = _leg(s, leg["role"])
    assert (await alp.positions()).get(sym, 0) == 0  # bought back exactly once
    assert [b for b in _app_closes(alp) if b["symbol"] == sym] == []
    assert s["status"] == "settled" and s["reconciliation"]["ok"], s.get("reason")
    assert leg["status"] == "stopped"
    fills = [f for f in s["fills"] if f["role"] == leg["role"] and f["kind"] == "stop"]
    assert [(f["order_id"], f["qty"]) for f in fills] == [(ref, leg["qty"])]


@pytest.mark.asyncio
async def test_lookup_outage_hidden_stop_fills_first_and_is_never_doubled(monkeypatch):
    """Reviewer probe 2: the same, but the client id lookup errors throughout."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag=0)
    real_find = alp.find_by_ref

    async def err(ref):
        if ref in st["refs"]:
            return "error", None
        return await real_find(ref)
    alp.find_by_ref = err
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    await _run_to(clock, task, at(D, 10, 0))
    sym = leg["occ"].replace(" ", "")
    assert _leg(await store.get_session(KEY, D), leg["role"])["broker_stop"]["status"] == "unresolved"
    _cross_stop_later(feed, leg, at(D, 10, 10))
    await _run_to(clock, task, at(D, 10, 2))
    await alp.get_order(ref)
    assert alp.orders[ref]["status"] == "filled"
    s = await task
    leg = _leg(s, leg["role"])
    assert (await alp.positions()).get(sym, 0) == 0
    assert [b for b in _app_closes(alp) if b["symbol"] == sym] == []
    assert s["status"] == "settled" and s["reconciliation"]["ok"], s.get("reason")
    assert leg["status"] == "stopped"


@pytest.mark.asyncio
async def test_a_foreign_order_on_the_leg_blocks_replacement_and_is_swept_before_the_close(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, land=False)
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    sym = leg["occ"].replace(" ", "")
    stray = (await alp.submit(_stray(sym), "stray", 1))["order_id"]
    await _run_to(clock, task, at(D, 10, 0))
    leg = _leg(await store.get_session(KEY, D), leg["role"])
    assert leg["broker_stop"]["status"] == "unresolved"
    assert leg["broker_stop"]["blocked_by"] == [stray] and _resting_stops(alp, sym) == []
    lvl = float(leg["stop_level"])
    feed.overrides[leg["symbol"]] = lambda t: (round(lvl + 0.05, 2), round(lvl + 0.15, 2))
    s = await task
    leg = _leg(s, leg["role"])
    assert s["status"] != "error" and not await store.halt_reason(key=KEY)
    assert alp.orders[stray]["status"] == "canceled"
    closes = [b for b in _app_closes(alp) if b["symbol"] == sym and b is not alp.orders[stray]["body"]]
    assert leg["status"] == "stopped" and closes and all(b["type"] == "limit" for b in closes)
    assert alp.bodies.index(closes[0]) > int(stray[1:]) - 1
    assert (await alp.positions()).get(sym, 0) == 0


@pytest.mark.asyncio
async def test_adopting_at_close_time_cancels_a_sibling_order_first(monkeypatch):
    """Finding 2: the app's stop fires while the stop is unresolved; the lookup now finds
    it and it is adopted, and a sibling app order on the same short is cancelled
    (confirmed) before the app closes it."""
    from app.strategies.iron_fly.runner import IronFlyRunner

    async def no_resolve(self, s, leg, **kw):
        return "pending"
    monkeypatch.setattr(IronFlyRunner, "_resolve_broker_stop", no_resolve)
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    sym = leg["occ"].replace(" ", "")
    stray = (await alp.submit(_stray(sym), "stray", 1))["order_id"]
    await _run_to(clock, task, at(D, 10, 0))
    st["refs"][ref] = 0                                # the lookup finds it from now on
    lvl = float(leg["stop_level"])
    feed.overrides[leg["symbol"]] = lambda t: (round(lvl + 0.05, 2), round(lvl + 0.15, 2))
    s = await task
    leg = _leg(s, leg["role"])
    assert s["status"] != "error", s.get("reason")
    assert leg["broker_stop"]["order_id"] == ref and leg["broker_stop"]["adopted"]
    assert alp.orders[stray]["status"] == "canceled"
    # The adopted stop is read back at once: here it had already triggered and fills as
    # the broker stop (else it is cancelled before the app's close). Closed exactly once.
    assert alp.orders[ref]["status"] in ("canceled", "filled")
    assert leg["status"] == "stopped"
    assert (await alp.positions()).get(sym, 0) == 0
    fills = [f for f in s["fills"] if f["role"] == leg["role"] and f["kind"] == "stop"]
    assert sum(f["qty"] for f in fills) == leg["qty"]


@pytest.mark.asyncio
async def test_an_old_unresolved_stop_that_turns_up_after_a_replacement_is_cancelled(monkeypatch):
    """Finding 3: the old stop was hidden from every read, so a new one was placed. When
    the old one turns up open, it is cancelled (confirmed): one working stop remains."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    hidden = {"on": True}
    real_orders_on = alp.orders_on

    async def orders_on(symbol, *, open_only):
        rows = await real_orders_on(symbol, open_only=open_only)
        return [o for o in rows if not (hidden["on"] and o["id"] in st["refs"])]
    alp.orders_on = orders_on
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    sym = leg["occ"].replace(" ", "")
    await _run_to(clock, task, at(D, 9, 47))
    leg = _leg(await store.get_session(KEY, D), leg["role"])
    new_id = leg["broker_stop"]["order_id"]
    assert leg["broker_stop"]["status"] == "working" and new_id != ref
    assert sorted(_resting_stops(alp, sym)) == sorted([ref, new_id])     # the old one is live
    hidden["on"], st["refs"][ref] = False, 0
    await _run_to(clock, task, at(D, 9, 49))
    s = await store.get_session(KEY, D)
    leg = _leg(s, leg["role"])
    assert s["status"] == "open", s.get("reason")
    assert alp.orders[ref]["status"] == "canceled"
    assert _resting_stops(alp, sym) == [new_id]
    assert any(h.get("ref") == ref and h.get("settled") == "canceled"
               for h in leg["broker_stop"]["history"])
    await _finish(task)


@pytest.mark.asyncio
async def test_a_transient_order_read_error_at_close_retries_without_a_halt(monkeypatch):
    """Finding 5: the leg's orders can't be listed when the app's stop fires: no halt,
    no blind close; the leg stays "stopping" and closes once the read works."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, land=False)
    alerts = []
    params = replace(live_params(monkeypatch), broker_stop_retry_seconds=3600.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex, alerts=alerts)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    sym = leg["occ"].replace(" ", "")
    await _run_to(clock, task, at(D, 10, 0))
    alp.list_error = True
    lvl = float(leg["stop_level"])
    feed.overrides[leg["symbol"]] = lambda t: (round(lvl + 0.05, 2), round(lvl + 0.15, 2))
    await _run_to(clock, task, at(D, 10, 1))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open" and not await store.halt_reason(key=KEY)
    assert _leg(mid, leg["role"])["status"] == "stopping"
    assert [b for b in _app_closes(alp) if b["symbol"] == sym] == []
    assert sum(1 for _, m in alerts if "can't list Alpaca orders" in m) == 1
    alp.list_error = False
    s = await task
    leg = _leg(s, leg["role"])
    assert leg["status"] == "stopped" and s["status"] != "error"
    assert (await alp.positions()).get(sym, 0) == 0


@pytest.mark.asyncio
async def test_restart_sweep_of_an_unadopted_stop_leads_to_a_fresh_stop(monkeypatch):
    """Finding 7: on the restart the lookup errors, so the landed stop isn't adopted and
    the restart sweep cancels it. Once the lookup works it reads "canceled" with no fill
    (it never rested past the sweep), so a fresh stop is placed instead of the leg being
    left to the app's stop for the rest of the day."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    mode = {"error": False}
    inner = alp.find_by_ref

    async def find(ref):
        if mode["error"] and ref in st["refs"]:
            return "error", None
        return await inner(ref)
    alp.find_by_ref = find
    await _crash_at(make(clock, feed, replace(live_params(monkeypatch),
                                              broker_stop_retry_seconds=3600.0),
                         executor=ex).run_session(D), clock, at(D, 9, 50))
    (ref,) = st["refs"]
    mode["error"] = True
    clock.t = at(D, 9, 55)
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch),
                                      executor=TestExec(feed, clock)).run_session(D))
    await _run_to(clock, task, at(D, 9, 55, 30))
    assert alp.orders[ref]["status"] == "canceled"     # swept by the restart check
    mode["error"], st["refs"][ref] = False, 0
    await _run_to(clock, task, at(D, 9, 57))
    s = await store.get_session(KEY, D)
    assert s["status"] == "open", s.get("reason")
    leg = next(l for l in s["legs"] if l["action"] == "SELL" and
               any(h.get("ref") == ref for h in (l.get("broker_stop") or {}).get("history") or []))
    sym = leg["occ"].replace(" ", "")
    assert leg["broker_stop"]["status"] == "working" and leg["broker_stop"]["order_id"] != ref
    assert _resting_stops(alp, sym) == [leg["broker_stop"]["order_id"]]
    await _finish(task)


@pytest.mark.asyncio
async def test_two_working_orders_on_one_leg_halt(monkeypatch):
    """The one case that still halts: the ref lookup finds the unknown stop while
    another app order also rests on the same short."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag=4)       # the executor's lookup + a few runner lookups miss
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    await _until_unknown(clock, task, st, at(D, 9, 50))
    (ref,) = st["refs"]
    stray = alp.orders[ref]["body"]
    await alp.submit(dict(stray), "stray", int(stray["qty"]))      # a second resting order
    s = await task
    assert s["status"] == "error" and "two working orders" in s["reason"]


@pytest.mark.asyncio
async def test_restart_adopts_an_unresolved_stop_that_alpaca_has(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = replace(live_params(monkeypatch), broker_stop_lookup_poll_seconds=3600.0)
    st = unknown_stops(alp, lag=2)       # the executor's and the runner's first lookups miss
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock, at(D, 9, 50))
    (ref,) = st["refs"]
    mid = await store.get_session(KEY, D)
    assert next(l for l in mid["legs"] if (l.get("broker_stop") or {}).get("ref") == ref
                )["broker_stop"]["status"] == "unresolved"
    clock.t = at(D, 9, 55)
    task = asyncio.ensure_future(make(clock, feed, params, executor=TestExec(feed, clock))
                                 .run_session(D))
    await _run_to(clock, task, at(D, 9, 56))
    s = await store.get_session(KEY, D)
    assert s["status"] == "open", s.get("reason")
    leg = next(l for l in s["legs"] if (l.get("broker_stop") or {}).get("ref") == ref)
    assert leg["broker_stop"]["status"] == "working" and leg["broker_stop"]["order_id"] == ref
    assert alp.orders[ref]["status"] == "new"           # kept, not swept
    assert len(_stops(alp)) == 2 and len(_resting_stops(alp)) == 2
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_restart_re_places_an_unresolved_stop_that_never_landed(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = replace(live_params(monkeypatch), broker_stop_retry_seconds=3600.0)
    st = unknown_stops(alp, land=False)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock, at(D, 9, 50))
    (ref,) = st["refs"]
    clock.t = at(D, 9, 55)
    task = asyncio.ensure_future(make(clock, feed, params, executor=TestExec(feed, clock))
                                 .run_session(D))
    await _run_to(clock, task, at(D, 9, 56))
    s = await store.get_session(KEY, D)
    assert s["status"] == "open", s.get("reason")
    leg = next(l for l in s["legs"] if any(h.get("ref") == ref
                                           for h in (l.get("broker_stop") or {}).get("history") or []))
    assert leg["broker_stop"]["status"] == "working"
    assert _resting_stops(alp, leg["occ"].replace(" ", "")) == [leg["broker_stop"]["order_id"]]
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# --- re-review items: adopted-under-a-later-ref, stale old orders, partial terminal --
def _two_unknowns(alp, *, hide_first_until_second=True):
    """First stop POST: unknown but it LANDED (ref ``first``; the client id lookup misses
    while ``state['find_first']`` is False, and the open-order listing hides it until the
    second POST). Second stop POST: unknown and never landed (ref "lostB")."""
    real_submit, real_find, real_orders_on = alp.submit, alp.find_by_ref, alp.orders_on
    state = {"calls": 0, "first": None, "find_first": False, "sym": None}

    async def submit(body, intent, qty):
        if body.get("type") in STOP_TYPES and state["calls"] < 2 \
                and state["sym"] in (None, body["symbol"]):     # one leg's stop only
            state["sym"] = body["symbol"]
            state["calls"] += 1
            if state["calls"] == 1:
                state["first"] = (await real_submit(body, intent, qty))["ref"]
                ref = state["first"]
            else:
                alp.bodies.append(body)
                ref = "lostB"
            return {"transmitted": False, "unknown_state": True, "ref": ref,
                    "detail": "Alpaca HTTP 503"}
        return await real_submit(body, intent, qty)

    async def find(ref):
        if ref == state["first"] and not state["find_first"]:
            return "missing", None
        return await real_find(ref)

    async def orders_on(symbol, *, open_only):
        rows = await real_orders_on(symbol, open_only=open_only)
        if hide_first_until_second and state["calls"] < 2:
            rows = [o for o in rows if o["id"] != state["first"]]
        return rows
    alp.submit, alp.find_by_ref, alp.orders_on = submit, find, orders_on
    return state


@pytest.mark.asyncio
async def test_an_order_adopted_under_a_later_ref_is_never_cancelled_as_an_old_ref(monkeypatch):
    """Re-review A: the first (hidden) stop is adopted by its body while the record
    carries the second ref; once the first ref's lookup works, the old-ref check sees it
    IS the current broker stop and leaves it alone."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = _two_unknowns(alp)
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    leg = None
    while clock.now() < at(D, 9, 50) and not task.done():
        clock.hold_at(clock.now())      # the runner waits while the test reads the DB
        mid = await store.get_session(KEY, D)
        leg = next((l for l in (mid or {}).get("legs") or [] if st["first"]
                    and (l.get("broker_stop") or {}).get("order_id") == st["first"]
                    and (l.get("broker_stop") or {}).get("status") == "working"), None)
        if leg is not None:
            break                       # still parked for the setup below
        clock.release()
        await asyncio.sleep(0)
    assert leg is not None and leg["broker_stop"]["ref"] == "lostB"
    first = st["first"]
    st["find_first"] = True                             # the old ref is now findable
    await _run_to(clock, task, clock.now() + timedelta(seconds=90))
    s = await store.get_session(KEY, D)
    leg = _leg(s, leg["role"])
    assert s["status"] == "open", s.get("reason")
    assert alp.orders[first]["status"] == "new"        # the live broker stop survived
    assert leg["broker_stop"]["order_id"] == first and leg["broker_stop"]["status"] == "working"
    assert any(h.get("ref") == first and h.get("settled") == "adopted"
               for h in leg["broker_stop"]["history"])
    await _finish(task)


@pytest.mark.parametrize("broker_stop_fills", [False, True])
@pytest.mark.asyncio
async def test_a_stale_old_order_never_outlives_its_closed_leg(monkeypatch, broker_stop_fills):
    """Re-review B: an old unknown placement shows up (in the listing only) after its
    replacement is working. Whether the app closes the leg (backstop) or the broker stop
    fills, the old order is cancelled (confirmed) so no buy-to-close is left on the
    flat contract."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    hidden = {"on": True}
    real_orders_on = alp.orders_on

    async def orders_on(symbol, *, open_only):
        rows = await real_orders_on(symbol, open_only=open_only)
        return [o for o in rows if not (hidden["on"] and o["id"] in st["refs"])]
    alp.orders_on = orders_on
    task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch), executor=ex)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    sym = leg["occ"].replace(" ", "")
    await _run_to(clock, task, at(D, 9, 47))
    leg = _leg(await store.get_session(KEY, D), leg["role"])
    new_id = leg["broker_stop"]["order_id"]
    assert leg["broker_stop"]["status"] == "working" and new_id != ref
    hidden["on"] = False                                 # listed now; its lookup still misses
    if not broker_stop_fills:
        alp.stops_never_trigger = True
    lvl = float(leg["stop_level"])
    feed.overrides[leg["symbol"]] = lambda t: (round(lvl + 0.05, 2), round(lvl + 0.15, 2))
    s = await task
    leg = _leg(s, leg["role"])
    assert s["status"] != "error", s.get("reason")
    assert leg["status"] == "stopped"
    assert alp.orders[ref]["status"] == "canceled"       # the stale order is gone
    assert _resting_stops(alp, sym) == []
    assert (await alp.positions()).get(sym, 0) == 0
    assert any(h.get("ref") == ref and h.get("settled") == "swept"
               for h in leg["broker_stop"]["history"])
    if not broker_stop_fills:
        closes = [b for b in _app_closes(alp) if b["symbol"] == sym]
        assert closes and alp.bodies.index(closes[0]) > int(ref[1:]) - 1


@pytest.mark.asyncio
async def test_a_partly_filled_terminal_unknown_stop_is_booked_once_and_settles(monkeypatch):
    """Re-review C: the unknown stop turns up cancelled after a partial fill. The fill is
    booked once and the stop record settles (no endless lookups); the remainder stays
    with the app's own stop."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    st = unknown_stops(alp, lag="never")
    lookups = []
    inner = alp.find_by_ref

    async def find(ref):
        lookups.append(ref)
        return await inner(ref)
    alp.find_by_ref = find
    params = replace(live_params(monkeypatch), broker_stop_retry_seconds=3600.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex, equity=6000.0)
                                 .run_session(D))
    ref, leg = await _unresolved_leg(clock, task, st)
    assert leg["qty"] == 2
    px = leg["broker_stop"]["stop_price"]
    alp.orders[ref].update(status="canceled", filled_qty="1", filled_avg_price=str(px))
    st["refs"][ref] = 0                                  # found from now on
    await _run_to(clock, task, at(D, 9, 50))
    s = await store.get_session(KEY, D)
    leg = _leg(s, leg["role"])
    assert s["status"] == "open", s.get("reason")
    fills = [f for f in s["fills"] if f["role"] == leg["role"] and f["kind"] == "stop"]
    assert [(f["order_id"], f["qty"]) for f in fills] == [(ref, 1)]
    assert leg["status"] == "open" and int(leg["exit_qty"]) == 1
    bs = leg["broker_stop"]
    assert (bs["status"], bs["order_id"], bs["recorded"]) == ("canceled", ref, 1)
    n = lookups.count(ref)
    await _run_to(clock, task, at(D, 9, 55))
    assert lookups.count(ref) == n                      # settled: never looked up again
    s = await store.get_session(KEY, D)
    assert len([f for f in s["fills"] if f.get("order_id") == ref]) == 1
    assert (await alp.positions()).get(leg["occ"].replace(" ", ""), 0) == -1   # matches
    await _finish(task)


@pytest.mark.asyncio
async def test_alpaca_port_orders_on_reads_status_open_and_filters_the_symbol(monkeypatch):
    """(c) The real port's per-contract read: Alpaca is asked for status=open (never a
    symbols filter), and app ownership + the symbol + open state are filtered here."""
    from app.broker import ledger
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    sym = "XSP261123C00600000"
    rows = [{"id": "1", "symbol": sym, "status": "new", "client_order_id": ac.tag("a")},
            {"id": "2", "symbol": "XSP261123P00600000", "status": "new",
             "client_order_id": ac.tag("b")},
            {"id": "3", "symbol": sym, "status": "new", "client_order_id": "manual-x"},
            {"id": "4", "symbol": sym, "status": "filled", "client_order_id": ac.tag("c")}]
    calls = []

    async def request(method, path, **kw):
        calls.append((method, path, dict(kw.get("params") or {})))
        return rows
    monkeypatch.setattr(ledger, "request", request)
    port = AlpacaPort(KEY)
    got = await port.orders_on(sym, open_only=True)
    assert [o["id"] for o in got] == ["1"]
    (method, path, params) = calls[-1]
    assert (method, path, params["status"]) == ("GET", "/v2/orders", "open")
    assert "symbols" not in params
    got = await port.orders_on(sym, open_only=False)
    assert [o["id"] for o in got] == ["1", "4"] and calls[-1][2]["status"] == "all"


# --- the app stop close at the fresh mid (user's FINAL rule, ADR-0011) -------------------
def _mid_params(monkeypatch):
    return replace(live_params(monkeypatch), stop_close_at_mid=True)


def _script(feed, steps):
    """Short call quote by time: ``steps`` is [(time, (bid, ask)), ...]; natural before."""
    def q(t):
        out = None
        for when, quote in steps:
            if t >= when:
                out = quote
        return out
    feed.overrides[feed.sym(D, "C", 600)] = q


def _logs(monkeypatch):
    seen = []
    from app.services import journal
    real = journal.log_event

    async def log_event(msg, **kw):
        seen.append((msg, kw.get("data")))
        return await real(msg, **kw)
    monkeypatch.setattr(journal, "log_event", log_event)
    return seen


@pytest.mark.asyncio
async def test_app_stop_close_rests_at_the_mid_with_no_cap_until_the_book_comes_to_it(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    _script(feed, [(at(D, 10, 0), (4.20, 4.32)),          # mid 4.26 -> 4.30 (nickel at/over $3)
                   (at(D, 10, 5), (4.27, 4.29))])         # the ask comes to the resting 4.30
    logs = _logs(monkeypatch)
    s = await make(clock, feed, _mid_params(monkeypatch), executor=ex).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped"
    assert sc["broker_stop"]["status"] == "canceled"      # retired before the mid close
    closes = _app_closes(alp)
    assert [float(b["limit_price"]) for b in closes] == [4.30]   # one order, never stepped
    assert all(b["type"] == "limit" for b in closes)
    assert not [b for b in alp.bodies if b.get("type") == "market"]
    assert alp.bodies.index(closes[0]) > alp.bodies.index(
        alp.orders[sc["broker_stop"]["order_id"]]["body"])
    assert sc["exit_price"] == pytest.approx(4.29)
    assert sc["exit_price"] > _cap(sc["stop_level"])      # no price cap under the final rule
    gaps = [d["seconds_unprotected"] for m, d in logs
            if d and "seconds_unprotected" in d and d.get("role") == "short_call"]
    assert len(gaps) == 1 and 290 <= gaps[0] <= 320, gaps


@pytest.mark.asyncio
async def test_app_stop_close_follows_the_mid_resending_only_on_a_tick_move(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    _script(feed, [(at(D, 10, 0), (4.20, 4.32)),          # 4.26 -> 4.30
                   (at(D, 10, 1), (4.21, 4.33)),          # 4.27 -> 4.30: no resend
                   (at(D, 10, 2), (4.40, 4.52)),          # 4.46 -> 4.50: resend
                   (at(D, 10, 4), (4.43, 4.45))])         # 4.44 -> 4.45: resend, fills at 4.45
    s = await make(clock, feed, _mid_params(monkeypatch), executor=ex).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["exit_price"] == pytest.approx(4.45)
    closes = _app_closes(alp)
    assert [float(b["limit_price"]) for b in closes] == [4.30, 4.50, 4.45]
    ids = [oid for oid, o in alp.orders.items() if o["body"] in closes]
    assert [alp.orders[i]["status"] for i in ids] == ["canceled", "canceled", "filled"]
    fills = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in fills) == sc["qty"]


@pytest.mark.asyncio
async def test_app_stop_close_under_three_dollars_is_on_the_penny(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    params = replace(live_params(monkeypatch, broker_stops=False), stop_close_at_mid=True)
    _script(feed, [(at(D, 10, 0), (2.90, 2.97))])         # mid 2.935 -> 2.94 (penny), never fills
    s = await make(clock, feed, params, executor=ex).run_session(D)
    sc = _leg(s, "short_call")
    assert sc.get("stop_triggered_at"), "the scripted quote must trigger the stop"
    closes = _app_closes(alp)
    assert closes and {float(b["limit_price"]) for b in closes} == {2.94}
    assert not [b for b in alp.bodies if b.get("type") == "market"]
    assert all(o["status"] in ("canceled", "filled", "expired")
               for o in alp.orders.values() if o["body"] in closes)   # none left resting


@pytest.mark.asyncio
async def test_restart_while_the_mid_stop_close_rests_cancels_it_before_any_new_close(monkeypatch):
    """A crash with the app's mid buy-to-close resting: the restart sweep cancels the
    orphan (confirmed) before anything else goes out, no broker stop is placed for the
    stopping short, the stop close resumes at the mid, and the short is closed exactly
    once in total."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    steps = [(at(D, 10, 0), (4.20, 4.32)),                # rests at 4.30
             (at(D, 10, 20), (4.27, 4.29))]               # fills after the restart
    _script(feed, steps)
    params = _mid_params(monkeypatch)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock,
                    at(D, 10, 3))
    mid = await store.get_session(KEY, D)
    assert _leg(mid, "short_call")["status"] == "stopping"
    orphan = [oid for oid, o in alp.orders.items() if o["body"] in _app_closes(alp)]
    assert len(orphan) == 1 and alp.orders[orphan[0]]["status"] == "new"
    n_stops, n_bodies = len(_stops(alp)), len(alp.bodies)
    clock.t = at(D, 10, 10)
    feed2 = XspFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    _script(feed2, steps)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] != "error", s.get("reason")
    assert alp.orders[orphan[0]]["status"] == "canceled"
    assert len(_stops(alp)) == n_stops                    # no stop placed for a stopping short
    new = alp.bodies[n_bodies:]
    assert new and all(b in _app_closes(alp) for b in new[:1])
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["exit_price"] == pytest.approx(4.29)
    fills = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in fills) == sc["qty"]      # closed once, never over-closed


@pytest.mark.asyncio
async def test_restart_while_the_entry_rests_at_the_mid_never_re_enters(monkeypatch):
    """A crash with the entry combo resting at the mid (unfilled): the restart cancels it
    (confirmed) and never sends another entry order today."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    params = replace(live_params(monkeypatch), entry_mid_tries=0, entry_reprice_step=0.0,
                     max_entry_concession=0.0,            # the exact-mid rule (it rests)
                     entry_price_basis="mid")
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock,
                    at(D, 9, 50))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "entering"
    combos = [oid for oid, o in alp.orders.items() if o["body"].get("order_class") == "mleg"]
    assert combos and alp.orders[combos[-1]]["status"] == "new"   # resting when it crashed
    n = len(alp.bodies)
    feed2 = XspFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] == "failed" and "not re-entering" in s["reason"], s.get("reason")
    assert alp.orders[combos[-1]]["status"] == "canceled"
    assert alp.bodies[n:] == []                           # nothing sent after the restart


@pytest.mark.asyncio
async def test_a_mid_stop_close_that_fills_while_down_halts_and_sends_no_second_close(monkeypatch):
    """The orphaned mid close fills while the app is down: the restart sees an Alpaca
    fill the session doesn't have, halts (fail closed) and never sends another close."""
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    steps = [(at(D, 10, 0), (4.20, 4.32)), (at(D, 10, 5), (4.27, 4.29))]
    _script(feed, steps)
    params = _mid_params(monkeypatch)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock,
                    at(D, 10, 3))
    orphan = [oid for oid, o in alp.orders.items() if o["body"] in _app_closes(alp)][0]
    clock.t = at(D, 10, 6)
    await alp.get_order(orphan)                            # Alpaca fills it while down
    assert alp.orders[orphan]["status"] == "filled"
    n = len(alp.bodies)
    feed2 = XspFeed(clock, flat(600.0))
    await feed2.contracts("XSP", D)
    _script(feed2, steps)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] == "error" and "differ" in s["reason"], s.get("reason")
    assert await store.halt_reason(key=KEY)
    assert [b for b in alp.bodies[n:] if b in _app_closes(alp)] == []


@pytest.mark.asyncio
async def test_a_rejected_mid_stop_close_alerts_once_and_backs_off(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    _script(feed, [(at(D, 10, 0), (4.20, 4.32))])
    real = alp.submit
    refused = []

    async def submit(body, intent, qty):
        if body.get("position_intent") == "buy_to_close" and body.get("type") == "limit":
            refused.append(clock.now())
            alp.bodies.append(body)
            return {"transmitted": False, "detail": "rejected by Alpaca: insufficient buying power"}
        return await real(body, intent, qty)
    alp.submit = submit
    alerts = []
    s = await make(clock, feed, _mid_params(monkeypatch), executor=ex,
                   alerts=alerts).run_session(D)
    stop_alerts = [m for k, m in alerts if k == "xsp_fly_stop_close"]
    assert len(stop_alerts) == 1 and "rejected" in stop_alerts[0]
    assert refused, "the mid close must have been tried"
    span = (refused[-1] - refused[0]).total_seconds()
    assert len(refused) <= span / 60 + 10                 # capped at one try a minute, not 1/s
    gaps = [(b - a).total_seconds() for a, b in zip(refused, refused[1:])]
    assert gaps[:3] == pytest.approx([2, 4, 8], abs=1.5)
    assert not [b for b in alp.bodies if b.get("type") == "market"]


# --- trade-stream wake-up and 4-decimal stop levels (PM backlog, 2026-12-21) --------------
class _Stream:
    """The shadow listener's view (``trade_stream.current()``): order snapshots."""
    def __init__(self):
        self.snapshots = {}


@pytest.mark.asyncio
async def test_a_broker_stop_fill_on_the_trade_stream_is_read_back_at_once(monkeypatch):
    """With the broker stop read back only every 10 minutes, a fill the trade stream
    reports at 10:00 is booked within a couple of seconds (read back over REST, never
    from the stream's data), not at the next poll."""
    from app.broker import trade_stream
    stream = _Stream()
    monkeypatch.setattr(trade_stream, "current", lambda: stream)
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = replace(live_params(monkeypatch), broker_stop_poll_seconds=600.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex).run_session(D))
    await _run_to(clock, task, at(D, 10, 0))
    sc = _leg(await store.get_session(KEY, D), "short_call")
    oid = sc["broker_stop"]["order_id"]
    o = alp.orders[oid]
    q = int(o["body"]["qty"])
    px = sc["broker_stop"]["stop_price"]
    o.update(status="filled", filled_qty=str(q), filled_avg_price=str(px), triggered=True)
    stream.snapshots[oid] = {"order": {"id": oid, "status": "filled", "filled_qty": str(q)},
                             "event": "fill"}
    await _run_to(clock, task, at(D, 10, 0, 5))
    mid = _leg(await store.get_session(KEY, D), "short_call")
    assert mid["status"] == "stopped", mid["status"]
    assert at(D, 10, 0) <= datetime.fromisoformat(mid["exit_time"]) <= at(D, 10, 0, 3)
    clock.release()
    await task


@pytest.mark.asyncio
async def test_without_a_stream_event_the_fill_waits_for_the_poll(monkeypatch):
    """Control: the same fill with no stream snapshot is not seen before the poll."""
    from app.broker import trade_stream
    monkeypatch.setattr(trade_stream, "current", lambda: _Stream())
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = replace(live_params(monkeypatch), broker_stop_poll_seconds=600.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex).run_session(D))
    await _run_to(clock, task, at(D, 10, 0))
    sc = _leg(await store.get_session(KEY, D), "short_call")
    o = alp.orders[sc["broker_stop"]["order_id"]]
    o.update(status="filled", filled_qty=o["body"]["qty"],
             filled_avg_price=str(sc["broker_stop"]["stop_price"]), triggered=True)
    await _run_to(clock, task, at(D, 10, 0, 5))
    assert _leg(await store.get_session(KEY, D), "short_call")["status"] == "open"
    clock.release()
    await task


@pytest.mark.asyncio
async def test_stop_levels_are_logged_to_four_decimals(monkeypatch):
    """12-15/12-16: a stored level of 5.445 was logged as 5.45. Logs now show it whole;
    the prices sent to Alpaca stay on the XSP tick."""
    import re
    from app.services import journal
    lines = []
    real = journal.log_event

    async def log_event(msg, **kw):
        lines.append(msg)
        return await real(msg, **kw)
    monkeypatch.setattr(journal, "log_event", log_event)
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D)
    placed = [m for m in lines if m.startswith("broker stop placed")]
    assert placed and all(re.search(r"stop level \d+\.\d{4} ", m) for m in placed)
    for stop in _stops(alp):
        assert _on_tick(float(stop["stop_price"])) and _on_tick(float(stop["limit_price"]))


@pytest.mark.asyncio
async def test_a_stream_ahead_of_rest_wakes_once_not_every_second(monkeypatch):
    """CODE REVIEWER #180: the stream says filled at 10:00 but Alpaca's REST still shows
    the stop working for 10 s. The runner reads it back once on the wake (plus nothing
    until the poll), logs one wake line, and books the fill at the next poll once REST
    shows it, never a read per second."""
    from app.broker import trade_stream
    from app.services import journal
    lines = []
    real_log = journal.log_event

    async def log_event(msg, **kw):
        lines.append(msg)
        return await real_log(msg, **kw)
    monkeypatch.setattr(journal, "log_event", log_event)
    stream = _Stream()
    monkeypatch.setattr(trade_stream, "current", lambda: stream)
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    params = replace(live_params(monkeypatch), broker_stop_poll_seconds=5.0)
    task = asyncio.ensure_future(make(clock, feed, params, executor=ex).run_session(D))
    await _run_to(clock, task, at(D, 10, 0))
    sc = _leg(await store.get_session(KEY, D), "short_call")
    oid = sc["broker_stop"]["order_id"]
    q = int(alp.orders[oid]["body"]["qty"])
    stream.snapshots[oid] = {"order": {"id": oid, "status": "filled", "filled_qty": str(q)},
                             "event": "fill"}
    reads = []
    real_read = ex.read_order

    async def read_order(o):
        if o == oid:
            reads.append(clock.now())
        return await real_read(o)
    ex.read_order = read_order
    await _run_to(clock, task, at(D, 10, 0, 10))              # REST still "working"
    assert len(reads) <= 3                                    # 1 wake + the 5 s polls
    assert sum(m.startswith("trade stream: broker stop") for m in lines) == 1
    o = alp.orders[oid]                                       # REST catches up
    o.update(status="filled", filled_qty=str(q),
             filled_avg_price=str(sc["broker_stop"]["stop_price"]), triggered=True)
    await _run_to(clock, task, at(D, 10, 0, 20))
    assert _leg(await store.get_session(KEY, D), "short_call")["status"] == "stopped"
    clock.release()
    await task


@pytest.mark.asyncio
async def test_restart_after_an_alpaca_lowered_close_places_no_stops(monkeypatch):
    """CODE REVIEWER #238 nit 1: restart recovery gates on the earlier of the stored and
    the shared close. The fly opened (16:00 close stored, no broker stops), then Alpaca's
    morning check lowered the close to 13:00 and the process restarted at 14:00: recovery
    must not place stops (or anything else) after the real close."""
    from app.services import trading_calendar as tc
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.2))
    await _crash_at(make(clock, feed, live_params(monkeypatch, broker_stops=False),
                         executor=ex).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    assert mid["status"] == "open" and mid["close_time"] == at(D, 16, 0)
    assert _stops(alp) == []
    tc.set_alpaca_override(D, at(D, 13, 0))
    try:
        clock.t = at(D, 14, 0)
        task = asyncio.ensure_future(make(clock, feed, live_params(monkeypatch),
                                          executor=TestExec(feed, clock)).run_session(D))
        await _run_to(clock, task, at(D, 14, 5))
        assert _stops(alp) == []                    # nothing placed past the real close
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    finally:
        tc.clear_alpaca_override(D)
