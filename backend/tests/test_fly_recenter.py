"""XSP iron fly re-centering of an unfilled entry (user 2026-12-15, ADR-0019).

While nothing has filled, once the live XSP spot has been at least recenter_distance (1.0)
from the body for recenter_confirm_seconds (3 s), the resting combo is cancel-confirmed and
the fly moves to the strike nearest the spot (same wing width, same 09:45 quantity), at
most once every recenter_cooldown_seconds (30 s). The new legs are saved before any order
is sent on them and must pass the freshness, max_leg_spread and stub checks first. Frozen
at the first fill. Fake Alpaca (a combo fills when its natural reaches the limit), simulated
clock, scripted spot.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_rc.db ../.venv/bin/python -m pytest tests/test_fly_recenter.py
"""
from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio

from app.strategies.iron_fly import store
from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import stub_expiry
from tests.test_fly_mid_entry import _run
from tests.test_fly_natural_entry import NAT, _logs, _script
from tests.test_iron_fly_alpaca import _bound_fake, _clean, _crash_at, _runner
from tests.test_iron_fly_sim import D, FakeFeed, SimClock, at


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


def steps(*pts):
    """Spot by time: pts = (from_time, level), ...; 600.2 before the first."""
    def f(t):
        cur = 600.2
        for when, level in pts:
            if t >= when:
                cur = level
        return cur
    return f


def _bodies(alp):
    """The body strike of every combo sent, in order (from its short call's OCC)."""
    out = []
    for b in alp.bodies:
        if b.get("order_class") != "mleg":
            continue
        sc = next(x for x in b["legs"] if x["side"] == "sell" and "C" in x["symbol"][-9:])
        out.append(int(sc["symbol"][-8:]) / 1000)
    return out


def _rest(clock, feed, alp):
    alp.open_polls = 10 ** 6                                   # nothing fills by itself


def _fill_only_on(body):
    """Let combos fill only when they are on ``body`` (and marketable)."""
    def prep(clock, feed, alp):
        real = alp._try_fill

        def try_fill(o):
            b = o["body"]
            if b.get("order_class") == "mleg" and _bodies_of(b) != body:
                return
            real(o)
        alp._try_fill = try_fill
    return prep


def _bodies_of(b):
    sc = next(x for x in b["legs"] if x["side"] == "sell" and "C" in x["symbol"][-9:])
    return int(sc["symbol"][-8:]) / 1000


# --- settings ------------------------------------------------------------------------
def test_recenter_defaults_and_settings():
    p = IronFlyParams()
    assert (p.recenter_distance, p.recenter_confirm_seconds,
            p.recenter_cooldown_seconds) == (1.0, 3.0, 30.0)
    from app.config import Settings
    x = IronFlyParams.for_xsp(Settings(xsp_fly_recenter_distance=2.0,
                                       xsp_fly_recenter_confirm_seconds=5.0,
                                       xsp_fly_recenter_cooldown_seconds=60.0))
    assert (x.recenter_distance, x.recenter_confirm_seconds,
            x.recenter_cooldown_seconds) == (2.0, 5.0, 60.0)
    assert IronFlyParams(recenter_distance=-1).validate()
    assert IronFlyParams(recenter_cooldown_seconds=-1).validate()


# --- the trigger ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_sustained_one_point_drift_recenters_once_and_fills_on_the_new_strikes(
        monkeypatch):
    logs = _logs(monkeypatch)
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)),
                                 prep=_fill_only_on(599.0))
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["body_strike"] == 599.0
    assert {l["strike"] for l in s["legs"]} == {599.0, 609.0, 589.0}
    assert s["contracts"] == sum(int(l["qty"]) for l in s["legs"] if l["role"] == "short_call")
    b = _bodies(alp)
    assert b[0] == 600.0 and b[-1] == 599.0 and b.count(599.0) >= 1
    rc = s["reconciliation"]["recenters"]
    assert len(rc) == 1
    assert (rc[0]["old_body"], rc[0]["new_body"]) == (600.0, 599.0)
    assert rc[0]["spot"] == pytest.approx(598.9)
    assert rc[0]["natural_before"] is not None and rc[0]["natural_after"] is not None
    first_599 = next(x["t"] for x, body in zip(seen, b) if body == 599.0)
    assert first_599 >= at(D, 9, 46, 3)                       # held 3 s first
    lines = [m for m, d in logs if m.startswith("entry re-centered: body 600 -> 599")]
    assert len(lines) == 1


@pytest.mark.asyncio
async def test_a_move_under_one_point_never_recenters():
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 599.1)), prep=_rest)
    assert set(_bodies(alp)) == {600.0}
    assert not (s.get("reconciliation") or {}).get("recenters")


@pytest.mark.asyncio
async def test_a_one_second_spike_never_recenters():
    path = steps((at(D, 9, 46), 598.5), (at(D, 9, 46, 1), 600.2))
    s, seen, alp, _ = await _run(NAT, path=path, prep=_rest)
    assert set(_bodies(alp)) == {600.0}


@pytest.mark.asyncio
async def test_a_second_move_waits_for_the_cooldown():
    path = steps((at(D, 9, 46), 598.9), (at(D, 9, 46, 10), 597.8))
    s, seen, alp, _ = await _run(NAT, path=path, prep=_rest)
    times = [x["t"] for x, body in zip(seen, _bodies(alp))]
    b = _bodies(alp)
    first_598 = next(t for t, body in zip(times, b) if body == 598.0)
    first_599 = next(t for t, body in zip(times, b) if body == 599.0)
    assert first_598 - first_599 >= (at(D, 9, 0, 30) - at(D, 9, 0, 0))
    assert [x["new_body"] for x in s["reconciliation"]["recenters"]] == [599.0, 598.0]


@pytest.mark.asyncio
async def test_off_when_the_distance_is_zero():
    s, seen, alp, _ = await _run(replace(NAT, recenter_distance=0),
                                 path=steps((at(D, 9, 46), 597.0)), prep=_rest)
    assert set(_bodies(alp)) == {600.0}


# --- frozen at the first fill --------------------------------------------------------
@pytest.mark.asyncio
async def test_a_fill_racing_the_cancel_abandons_the_recenter(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        # The 600 fly's quotes are pinned, so its natural never moves (no re-price
        # resend): the first cancel is the re-center's own, and it fills.
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12))])
        alp.fill_on_cancel = True
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)), prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["body_strike"] == 600.0 and set(_bodies(alp)) == {600.0}
    assert any("re-center to 599 abandoned" in m for m, d in logs)
    assert not (s.get("reconciliation") or {}).get("recenters")


@pytest.mark.asyncio
async def test_after_a_partial_fill_it_never_recenters(monkeypatch):
    """One fly of a 10-fly order fills at 09:45; the spot then moves 1.5 pt: the rest
    keeps chasing on the filled strikes (complete flies only), never re-centered."""
    from tests.test_iron_fly_alpaca import ex_for
    from tests.test_iron_fly_sim import make
    logs = _logs(monkeypatch)
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, steps((at(D, 9, 46), 598.7)))
    alp = await _bound_fake(clock, feed)
    alp.fill_cap, alp.fill_once = 1, True          # 1 fly fills, then nothing of that order
    s = await make(clock, feed, NAT, executor=ex_for(clock, feed, alp),
                   equity=50_000).run_session(D)
    asked = [int(b["qty"]) for b in alp.bodies if b.get("order_class") == "mleg"]
    assert asked[0] == 10 and len(asked) >= 2, (asked, s["reason"])    # chased on
    assert set(_bodies(alp)) == {600.0}                        # every order on 600
    assert {l["strike"] for l in s["legs"]} == {600.0, 610.0, 590.0}
    assert not (s.get("reconciliation") or {}).get("recenters")
    assert not [m for m, d in logs if "re-center" in m]        # not even attempted


# --- the new legs pass every check before an order --------------------------------
@pytest.mark.asyncio
async def test_new_strikes_without_quotes_wait_and_the_old_legs_are_never_priced_again():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        from datetime import timedelta
        for r in ("C", "P"):                                   # 599 body: only STALE quotes
            sym = feed.sym(D, r, 599)                          # (60 s old) till 9:46:20
            feed.overrides[sym] = (lambda t, r=r: (2.00, 2.02, t - timedelta(seconds=60))
                                   if t < at(D, 9, 46, 20) else _bs(feed, r, 599, t))
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)), prep=prep)
    b = _bodies(alp)
    from datetime import datetime
    t_rc = datetime.fromisoformat(s["reconciliation"]["recenters"][0]["time"])
    assert t_rc < at(D, 9, 46, 20)                             # moved before quotes came
    after = [(x["t"], body) for x, body in zip(seen, b) if x["t"] >= t_rc]
    assert after and all(body == 599.0 for _, body in after)   # never the old 600 legs
    assert min(t for t, _ in after) >= at(D, 9, 46, 20)        # waited for fresh quotes


@pytest.mark.asyncio
async def test_a_stubbed_new_book_is_held_with_no_order():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        for r in ("C", "P"):                                   # 599 shorts: 0.14 wide each
            feed.overrides[feed.sym(D, r, 599)] = (
                lambda t, r=r: (1.95, 2.09) if t < at(D, 9, 46, 30) else _bs(feed, r, 599, t))
        for r, k in (("C", 609), ("P", 589)):
            feed.overrides[feed.sym(D, r, k)] = (
                lambda t, r=r, k=k: (0.05, 0.18) if t < at(D, 9, 46, 30) else _bs(feed, r, k, t))
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)), prep=prep)
    b = _bodies(alp)
    t599 = [x["t"] for x, body in zip(seen, b) if body == 599.0]
    assert t599 and min(t599) >= at(D, 9, 46, 30)              # held through the stub
    assert s["reconciliation"]["recenters"][0]["new_body"] == 599.0


def _bs(feed, r, k, t):
    """The fake feed's own model quote for a strike (bypassing the override)."""
    sym = feed.sym(D, r, k)
    o = feed.overrides.pop(sym)
    try:
        q = feed.quote(sym)
    finally:
        feed.overrides[sym] = o
    return None if q is None else (q.bid, q.ask)


# --- durable before the POST ---------------------------------------------------------
@pytest.mark.asyncio
async def test_a_restart_right_after_a_recenter_cancels_the_new_strike_order():
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, steps((at(D, 9, 46), 598.9)))
    alp = await _bound_fake(clock, feed)
    alp.open_polls = 10 ** 6
    await _crash_at(_runner(clock, feed, alp, NAT).run_session(D), clock, at(D, 9, 46, 8))
    mid = await store.get_session(_runner(clock, feed, alp, NAT).key, D)
    assert mid["status"] == "entering" and mid["body_strike"] == 599.0    # saved first
    resting = [o for o in alp.orders.values() if o["body"].get("order_class") == "mleg"
               and o["status"] in ("new", "partially_filled")]
    assert resting and all(_bodies_of(o["body"]) == 599.0 for o in resting)
    s = await _runner(clock, feed, alp, NAT).run_session(D)
    assert s["status"] == "failed" and "before any fill" in s["reason"], s["reason"]
    assert all(o["status"] == "canceled" for o in resting)                # by the restart


# --- CODE REVIEWER #138 ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_stale_spot_never_triggers_a_recenter():
    """S2: the trigger reads a FRESH spot only. Here the spot freezes (60 s old) from
    09:46 at a level 1.3 pt from the body: no re-center, all orders stay on 600."""
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        real = feed.spot

        def spot(ticker):
            sp = real(ticker)
            if clock.now() >= at(D, 9, 46):
                from datetime import timedelta
                from app.strategies.iron_fly.feed import Spot
                return Spot(598.9, clock.now() - timedelta(seconds=60))
            return sp
        feed.spot = spot
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert set(_bodies(alp)) == {600.0}
    assert not (s.get("reconciliation") or {}).get("recenters")


@pytest.mark.asyncio
async def test_an_implausible_book_on_the_new_strikes_is_never_priced():
    """S1 (ARCHITECT condition 3): after a re-center, a garbage book on the new strikes
    (mid credit at or over the 10-pt wing: shorts 5.95/6.05, wings 0.05/0.10 -> mid
    11.83) is held like bad data until it is plausible."""
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        for r in ("C", "P"):
            feed.overrides[feed.sym(D, r, 599)] = (
                lambda t, r=r: (5.95, 6.05) if t < at(D, 9, 46, 40) else _bs(feed, r, 599, t))
        for r, k in (("C", 609), ("P", 589)):
            feed.overrides[feed.sym(D, r, k)] = (
                lambda t, r=r, k=k: (0.05, 0.10) if t < at(D, 9, 46, 40) else _bs(feed, r, k, t))
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)), prep=prep)
    assert s["reconciliation"]["recenters"][0]["new_body"] == 599.0
    t599 = [x["t"] for x, body in zip(seen, _bodies(alp)) if body == 599.0]
    assert t599 and min(t599) >= at(D, 9, 46, 40)
    assert all(x["limit"] < 10.0 for x in seen)


@pytest.mark.asyncio
async def test_after_a_recenter_slippage_is_measured_against_the_new_fly(monkeypatch):
    logs = _logs(monkeypatch)
    s, seen, alp, _ = await _run(NAT, path=steps((at(D, 9, 46), 598.9)),
                                 prep=_fill_only_on(599.0))
    rc = s["reconciliation"]["recenters"][0]
    assert s["mid_credit"] == pytest.approx(rc["mid_after"])
    assert rc["old_spot"] == pytest.approx(600.2) and rc["held_seconds"] >= 3


def test_the_backtest_replay_never_recenters():
    import inspect
    from app.strategies.iron_fly import backtest
    assert "recenter_distance=0.0" in inspect.getsource(backtest.replay)
