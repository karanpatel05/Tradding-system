"""XSP iron fly entry walk (user 2026-12-15, "15 s walk", ADR-0020).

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
