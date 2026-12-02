"""SPY iron fly broker-side stops: one Alpaca buy_to_close STOP (market) order per short
leg, placed as soon as the entry fills, triggered $0.10 below the 1.5x stop level, with
the app's own stop as the backstop. Fake Alpaca, simulated clock.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_bstop.db ../.venv/bin/python -m pytest tests/test_spy_broker_stops.py
"""
from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio

from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import stub_expiry
from tests.test_iron_fly_alpaca import (KEY, PA, _bound_fake, _clean, _crash_at, _runner)
from tests.test_iron_fly_sim import D, FakeFeed, SimClock, at, flat, ramp

PB = replace(PA, broker_stops=True)


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


def _leg(s, role):
    return next(l for l in s["legs"] if l["role"] == role)


def _stops(alp):
    return [b for b in alp.bodies if b.get("type") == "stop"]


def _app_closes(alp):
    return [b for b in alp.bodies if b.get("position_intent") == "buy_to_close"
            and b.get("type") != "stop"]


@pytest.mark.asyncio
async def test_stops_are_placed_right_after_the_entry_fills():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PB).run_session(D)
    stops = _stops(alp)
    assert len(stops) == 2
    for role in ("short_call", "short_put"):
        leg = _leg(s, role)
        bs = leg["broker_stop"]
        want = L.round_to_tick(leg["stop_level"] - 0.10, 0.01, "down")
        assert bs["stop_price"] == pytest.approx(want)
        body = next(b for b in stops if b["stop_price"] == f"{want:.2f}")
        assert (body["side"], body["position_intent"], body["time_in_force"], body["qty"]) == (
            "buy", "buy_to_close", "day", str(leg["qty"]))
    # Placed immediately after the combo, before any monitoring orders.
    assert alp.bodies.index(stops[0]) == next(
        i for i, b in enumerate(alp.bodies) if b.get("order_class") == "mleg"
        and alp.orders.get(f"o{i + 1}", {}).get("status") == "filled") + 1


@pytest.mark.asyncio
async def test_broker_stop_fills_and_the_app_sends_no_close_of_its_own():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PB).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    assert _app_closes(alp) == []                       # no double close
    stop_fill = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert len(stop_fill) == 1 and stop_fill[0]["order_id"] == sc["broker_stop"]["order_id"]
    # Triggered $0.10 early, so it fills near (not far beyond) the 1.5x level.
    assert sc["exit_price"] >= sc["broker_stop"]["stop_price"] - 1e-9
    assert _leg(s, "short_put")["status"] == "open" or s["status"] in ("expiry_pending",
                                                                       "settled")


@pytest.mark.asyncio
async def test_rejected_stop_leaves_the_app_stop_in_charge(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    alp.reject_stops = "stop orders not allowed"
    alerts = []
    s = await _runner(clock, feed, alp, PB, alerts=alerts).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["broker_stop"]["status"] == "rejected"
    assert sc["status"] == "stopped" and len(_app_closes(alp)) == 1   # the backstop closed it
    assert any("broker_stop" in k for k, _ in alerts)


@pytest.mark.asyncio
async def test_backstop_takes_over_when_the_broker_stop_never_fires():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 11, 0), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    alp.stops_never_trigger = True
    s = await _runner(clock, feed, alp, PB).run_session(D)
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "canceled"
    assert len(_app_closes(alp)) >= 1
    # Exactly one close filled for the leg: never the stop AND the app.
    closes = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in closes) == sc["qty"]


@pytest.mark.asyncio
async def test_unknown_stop_placement_halts():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    alp = await _bound_fake(clock, feed)
    real = alp.submit

    async def lost_stop(body, intent, qty):
        out = await real(body, intent, qty)
        if body.get("type") == "stop":
            alp.lookup = "error"
            return {"transmitted": False, "unknown_state": True, "ref": out.get("ref")}
        return out
    alp.submit = lost_stop
    s = await _runner(clock, feed, alp, PB).run_session(D)
    assert s["status"] == "error" and "broker stop" in s["reason"]
    assert await store.halt_reason(key=KEY)


@pytest.mark.asyncio
async def test_restart_keeps_the_stops_and_books_a_fill_that_landed_while_down():
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 12, 30), 600.0, 603.5)
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    await _crash_at(_runner(clock, feed, alp, PB).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    ids = {r: _leg(mid, r)["broker_stop"]["order_id"] for r in ("short_call", "short_put")}
    # While the app is down the market runs through the call's stop and Alpaca fills it.
    clock.t = at(D, 12, 45)
    await alp.get_order(ids["short_call"])
    assert alp.orders[ids["short_call"]]["status"] == "filled"
    feed2 = FakeFeed(clock, path)
    await feed2.contracts("SPY", D)
    s = await _runner(clock, feed2, alp, PB).run_session(D)
    assert s["status"] != "error", s.get("reason")
    assert alp.orders[ids["short_put"]]["status"] in ("new", "expired", "filled")  # kept
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    assert _app_closes(alp) == []


@pytest.mark.asyncio
async def test_pre_close_flatten_cancels_the_stops_first():
    from tests.test_iron_fly_sim import PRE, bid_wings_late
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.0))
    bid_wings_late(feed)
    alp = await _bound_fake(clock, feed)
    params = replace(PRE, mode="alpaca_paper", broker_stops=True)
    s = await _runner(clock, feed, alp, params).run_session(D)
    for role in ("short_call", "short_put"):
        leg = _leg(s, role)
        assert leg["broker_stop"]["status"] == "canceled" and leg["status"] == "closed"
        oid = leg["broker_stop"]["order_id"]
        assert alp.orders[oid]["status"] == "canceled"


def test_settings_turn_broker_stops_on_live_and_off_for_replays():
    from app.config import get_settings
    st = get_settings()
    assert st.xsp_fly_broker_stops is True and st.xsp_fly_broker_stop_offset == pytest.approx(0.10)
    assert IronFlyParams.for_spy(st).broker_stops is True
    assert IronFlyParams.for_spy(st, pre_expiry_close=True).broker_stops is False
    assert IronFlyParams().broker_stops is False
    assert IronFlyParams(broker_stop_offset=-0.1).validate()


@pytest.mark.asyncio
async def test_order_helper_builds_a_stop_market_body(monkeypatch):
    from app.broker import orders
    from app.config import get_settings
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(st, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(st, "enable_live_orders", True)
    sent = []

    async def intent(*a, **k):
        return "ref"

    async def submit(body, ref, what, before):
        sent.append(body)
        return {"transmitted": True, "order_id": "s1", "ref": ref}
    import app.engine.order_store as order_store
    monkeypatch.setattr(order_store, "record_intent", intent)
    monkeypatch.setattr(orders, "_submit_before_cutoff", submit)
    out = await orders.submit_option_order("SPY261202C00600000", "buy", 1, order_type="stop",
                                           stop_price=3.556, position_intent="buy_to_close")
    assert out["transmitted"]
    (b,) = sent
    assert (b["type"], b["stop_price"], b["side"], b["time_in_force"]) == ("stop", "3.56", "buy",
                                                                          "day")
    assert "limit_price" not in b
    bad = await orders.submit_option_order("SPY261202C00600000", "buy", 1, order_type="stop",
                                           stop_price=None, position_intent="buy_to_close")
    assert not bad["transmitted"]
