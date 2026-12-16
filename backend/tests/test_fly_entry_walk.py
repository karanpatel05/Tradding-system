"""XSP iron fly entry walk (user 2026-12-15, "15 s walk", ADR-0021).

Each try's limit = live natural + round_down(0.5 x live gap x max(0, 1 - t/15)), t =
seconds since the fly's first order: it starts halfway between the natural and the mid
and reaches the natural at 15 s, then follows today's natural rule. The clock starts at
the first order after any waits, restarts on a re-center, and partial fills keep it.
Fake Alpaca (a combo fills when its natural reaches the limit), simulated clock.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_ew.db ../.venv/bin/python -m pytest tests/test_fly_entry_walk.py
"""
from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio

from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import stub_expiry
from tests.test_fly_mid_entry import _run
from tests.test_fly_natural_entry import CLEAN, NAT, STUB, _logs, _script
from tests.test_iron_fly_alpaca import _clean
from tests.test_iron_fly_sim import D, at

WALK = replace(NAT, entry_walk_fraction=0.5, entry_walk_seconds=15.0)
WIDE = ((1.98, 2.06), (0.08, 0.14))     # mid 3.82, natural 3.68: gap 0.14 -> +0.07 at t=0


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


def _rest(clock, feed, alp):
    alp.open_polls = 10 ** 6


def test_the_walk_defaults_and_settings():
    p = IronFlyParams()
    assert (p.entry_walk_fraction, p.entry_walk_seconds) == (0.5, 15.0)
    from app.config import Settings
    x = IronFlyParams.for_xsp(Settings(xsp_fly_entry_walk_fraction=0.3,
                                       xsp_fly_entry_walk_seconds=20.0))
    assert (x.entry_walk_fraction, x.entry_walk_seconds) == (0.3, 20.0)
    assert IronFlyParams(entry_walk_fraction=1.5).validate()
    assert IronFlyParams(entry_walk_seconds=-1).validate()


@pytest.mark.asyncio
async def test_the_walk_starts_at_half_the_gap_and_steps_down_to_the_natural():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *WIDE)])
    s, seen, alp, _ = await _run(WALK, prep=prep)
    limits = [x["limit"] for x in seen]
    assert limits[0] == pytest.approx(3.75)                    # 3.68 + 0.07
    assert limits == sorted(limits, reverse=True)              # only ever steps down
    assert limits[-1] == pytest.approx(3.68)                   # rests at the natural
    t_nat = next(x["t"] for x in seen if x["limit"] == pytest.approx(3.68))
    assert at(D, 9, 45, 12) <= t_nat <= at(D, 9, 45, 17)       # reached by about 15 s
    assert len(set(limits)) == len(limits)                     # one order per cent step


@pytest.mark.asyncio
async def test_a_fill_during_the_walk_is_logged_with_its_improvement(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), *WIDE),
                       (at(D, 9, 45, 5), (2.01, 2.06), (0.08, 0.14))])   # natural 3.74
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    line = [(m, d) for m, d in logs if m.startswith("entry walk:")]
    assert len(line) == 1
    m, d = line[0]
    assert "filled during the walk: yes" in m and d["filled_in_walk"] is True
    assert d["vs_natural"] is not None and d["vs_natural"] >= 0


@pytest.mark.asyncio
async def test_with_no_gap_the_walk_is_the_natural_rule():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), (2.00, 2.00), (0.10, 0.10))])  # mid = natural 3.80
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert [x["limit"] for x in seen] == [3.80]


@pytest.mark.asyncio
async def test_off_prices_the_first_order_at_the_natural():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *WIDE)])
    s, seen, alp, _ = await _run(replace(WALK, entry_walk_seconds=0.0), prep=prep)
    assert [x["limit"] for x in seen] == [3.68]


@pytest.mark.asyncio
async def test_the_stub_hold_is_unchanged_during_the_walk():
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *CLEAN), (at(D, 9, 45, 5), *STUB)])
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert all(x["t"] < at(D, 9, 45, 5) for x in seen)         # nothing sent in the stub


@pytest.mark.asyncio
async def test_the_clock_starts_at_the_first_order_after_a_signal_wait():
    """A stub at the signal holds the first order until 09:46:00; the walk then starts
    there (half the gap), not at 09:45."""
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *STUB), (at(D, 9, 46), *WIDE)])
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert seen[0]["t"] >= at(D, 9, 46) and seen[0]["limit"] == pytest.approx(3.75)


@pytest.mark.asyncio
async def test_a_recenter_restarts_the_walk():
    from tests.test_fly_recenter import _bodies, steps
    s, seen, alp, _ = await _run(WALK, path=steps((at(D, 9, 46), 598.9)), prep=_rest)
    b = _bodies(alp)
    first_599 = next(i for i, body in enumerate(b) if body == 599.0)
    on_599 = [x for x, body in zip(seen, b) if body == 599.0]
    # The new fly's first order sits above its natural again (the walk restarted).
    assert on_599[0]["limit"] > min(x["limit"] for x in on_599) or len(on_599) == 1
    assert first_599 > 0
    rc = s["reconciliation"]["recenters"][0]
    assert on_599[0]["limit"] >= round(rc["natural_after"], 2) + 0.01 - 1e-9


@pytest.mark.asyncio
async def test_partial_fills_keep_the_walk_clock():
    """One fly fills at the first (walk) price; the remainder keeps the same clock, so
    it is at the natural by 15 s after the FIRST order, not 15 s after the partial."""
    from tests.test_iron_fly_alpaca import _bound_fake, ex_for
    from tests.test_iron_fly_sim import FakeFeed, SimClock, flat, make
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = await _bound_fake(clock, feed)
    from tests.test_fly_mid_entry import _watch
    seen = _watch(alp, clock, feed)
    _script(feed, [(at(D, 9, 0), (2.03, 2.06), (0.08, 0.14)),          # natural 3.78
                   (at(D, 9, 45, 1), *WIDE)])                         # natural 3.68
    alp.fill_cap, alp.fill_once = 1, True                    # 1 fly per order, then nothing
    s = await make(clock, feed, WALK, executor=ex_for(clock, feed, alp),
                   equity=50_000).run_session(D)
    t0 = seen[0]["t"]
    at_nat = [x["t"] for x in seen if x["limit"] == pytest.approx(3.68)]
    assert at_nat and (at_nat[0] - t0).total_seconds() <= 17


# --- CODE REVIEWER #150 ------------------------------------------------------------------
def _tries(logs):
    return [d for m, d in logs if m.startswith("entry try")]


@pytest.mark.asyncio
async def test_a_one_cent_gap_sends_no_walked_price_and_logs_not_attempted(monkeypatch):
    """S1: 0.5 x 0.01 rounds down to 0: the only order is at the natural, so the walk
    was not attempted and nothing filled 'during the walk'."""
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.01), (0.10, 0.10))])   # mid 3.81, nat 3.80
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert [x["limit"] for x in seen] == [3.80]
    (m, d), = [(m, d) for m, d in logs if m.startswith("entry walk:")]
    assert d["attempted"] is False and d["filled_in_walk"] is False and "no gap" in m


@pytest.mark.asyncio
async def test_a_fill_on_the_natural_after_the_walk_counts_as_not_in_the_walk(monkeypatch):
    """S1: Alpaca never fills above the natural here, so only the order AT the natural
    fills: attempted (walked orders were sent) but filled during the walk: no."""
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), *WIDE)])
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    (m, d), = [(m, d) for m, d in logs if m.startswith("entry walk:")]
    assert d["attempted"] is True and d["walked_orders"] >= 1
    assert d["filled_in_walk"] is False and d["vs_natural"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_the_walk_offset_rounds_down_toward_the_natural():
    """S3a: gap 0.13 -> 0.5 x 0.13 = 0.065 -> +0.06 (not 0.07)."""
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), (1.985, 2.06), (0.08, 0.135))])  # nat 3.70, gap 0.125->
    s, seen, alp, _ = await _run(WALK, prep=prep)
    # natural 3.97 - 0.27 = 3.70; mid 4.045 - 0.215 = 3.83; gap 0.13 -> offset 0.06
    assert seen[0]["limit"] == pytest.approx(3.76)


@pytest.mark.asyncio
async def test_the_clock_starts_at_the_first_order_not_at_the_entry_loop():
    """S3b: a data wait INSIDE the entry loop (a leg quote goes stale right after the
    signal, until 09:45:20) does not use up the walk: the first order still starts at
    half the gap."""
    from datetime import timedelta

    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *WIDE)])
        sym = feed.sym(D, "C", 610)
        reads = {"n": 0}

        def wing(t):
            reads["n"] += 1
            if reads["n"] > 1 and t < at(D, 9, 45, 20):              # the signal's read is fresh
                return (0.08, 0.14, t - timedelta(seconds=60))
            return (0.08, 0.14)
        feed.overrides[sym] = wing
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert seen[0]["t"] >= at(D, 9, 45, 20)
    assert seen[0]["limit"] == pytest.approx(3.75)               # still natural + 0.07


@pytest.mark.asyncio
async def test_a_partial_fill_does_not_restart_the_walk():
    """S3c: after 1 fly fills on the first order, the remainder's order continues the
    walk's decay (lower than the first order's offset), not a fresh half gap."""
    from tests.test_fly_mid_entry import _watch
    from tests.test_iron_fly_alpaca import _bound_fake, ex_for
    from tests.test_iron_fly_sim import FakeFeed, SimClock, flat, make
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = await _bound_fake(clock, feed)
    seen = _watch(alp, clock, feed)
    _script(feed, [(at(D, 9, 0), *WIDE)])                             # nat 3.68, gap 0.14
    alp.fill_cap, alp.fill_once = 1, True
    real = alp._try_fill
    first = {}

    def try_fill(o):                     # the FIRST combo fills 1 fly at once, whatever
        b = o["body"]                    # its walked price; later ones fill only at the
        if b.get("order_class") == "mleg" and not first:    # natural (the fake's rule)
            first["id"] = o["id"]
        if b.get("order_class") == "mleg" and o["id"] == first["id"]:
            lp = b["limit_price"]
            b["limit_price"] = "-0.01"
            try:
                return real(o)
            finally:
                b["limit_price"] = lp
        return real(o)
    alp._try_fill = try_fill
    s = await make(clock, feed, WALK, executor=ex_for(clock, feed, alp),
                   equity=50_000).run_session(D)
    assert seen[0]["limit"] == pytest.approx(3.75)
    asked = [int(b["qty"]) for b in alp.bodies if b.get("order_class") == "mleg"]
    assert asked[0] > 1 and asked[1] == asked[0] - 1             # a partial, then the rest
    t = (seen[1]["t"] - seen[0]["t"]).total_seconds()
    expect = 3.68 + int(0.07 * (1 - t / 15) * 100 + 1e-9) / 100
    assert seen[1]["limit"] == pytest.approx(expect)             # the same clock
    assert seen[1]["limit"] < 3.75 or t < 15 / 7                 # not a fresh half gap


@pytest.mark.asyncio
async def test_a_refused_first_send_does_not_start_the_walk_clock():
    """S3d / S2: a 429 on the first walked order: the clock starts only at the first
    order actually placed, which therefore still carries the full half gap."""
    def prep(clock, feed, alp):
        _rest(clock, feed, alp)
        _script(feed, [(at(D, 9, 0), *WIDE)])
        real, n = alp.submit, {"k": 0}

        async def submit(body, intent, qty):
            if body.get("order_class") == "mleg" and n["k"] < 2:     # 2 x 429 = 4 s backoff
                n["k"] += 1
                return {"transmitted": False, "detail": "rejected by Alpaca: rate limit exceeded",
                        "http_status": 429}
            return await real(body, intent, qty)
        alp.submit = submit
    s, seen, alp, _ = await _run(WALK, prep=prep)
    assert seen[0]["t"] >= at(D, 9, 45, 4)
    assert seen[0]["limit"] == pytest.approx(3.75)


@pytest.mark.asyncio
async def test_walk_on_safety_invariants_hold_through_stubs_and_a_fill_in_a_hold(monkeypatch):
    """S2: with the walk ON (the production default), every price sent is at or above
    the natural floor and below the mid, nothing is sent in a stub, and a fill during a
    stub hold still gets its Alpaca stops at once."""
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        alp.open_polls = 70
        _script(feed, [(at(D, 9, 0), *WIDE),
                       (at(D, 9, 46), (2.07, 2.21), (0.05, 0.18))])   # stub, still marketable
    s, seen, alp, _ = await _run(replace(WALK, broker_stops=True), prep=prep)
    for t in _tries(logs):
        assert t["limit"] >= round(t["natural"] - 0.005, 2) - 1e-9
        assert t["limit"] < t["mid"] + 1e-9
    assert all(x["t"] < at(D, 9, 46) for x in seen)            # nothing sent in the stub
    assert s["status"] in ("open", "settled"), s["reason"]
    assert len([b for b in alp.bodies if b.get("type") in ("stop", "stop_limit")]) == 2


@pytest.mark.asyncio
async def test_walk_on_a_signal_stub_never_skips_and_the_walk_starts_after_it():
    s, seen, alp, _ = await _run(WALK, prep=lambda c, f, a: (
        _rest(c, f, a), _script(f, [(at(D, 9, 0), *STUB), (at(D, 9, 47), *WIDE)])))
    assert seen and seen[0]["t"] >= at(D, 9, 47)
    assert seen[0]["limit"] == pytest.approx(3.75)


@pytest.mark.asyncio
async def test_under_the_mid_basis_rollback_no_walk_line_is_logged(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), *WIDE)])
    await _run(replace(WALK, entry_price_basis="mid"), prep=prep)
    assert not [m for m, d in logs if m.startswith("entry walk:")]


def test_walk_settings_are_bounded():
    assert IronFlyParams(entry_walk_seconds=float("inf")).validate()
    assert IronFlyParams(entry_walk_seconds=61).validate()
    assert IronFlyParams(entry_walk_fraction=1.0).validate()
    assert not IronFlyParams(entry_walk_fraction=0.5, entry_walk_seconds=60).validate()
