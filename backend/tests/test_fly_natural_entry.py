"""XSP iron fly entry, user rule 2026-12-10, floor removed 2026-12-15 ("No floor at all"):
each try is priced at the FRESH natural credit of the 4-leg fly (short call bid + short
put bid - long call ask - long put ask), with no floor (entry_min_credit, unset by
default, can only raise it). A book whose natural is more than 0.20 below its mid (a stub
or a gap) is never priced: the resting order keeps resting and the book is read again
next second, never a skip. Same 1 s re-read and 1-cent-move resend, same quantity, every
order a complete 4-leg fly, until filled or 15:00. Each order sent logs the legs' top of
book with sizes. Fake Alpaca (combo fills when its natural reaches the limit), simulated
clock.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_nat.db ../.venv/bin/python -m pytest tests/test_fly_natural_entry.py
"""
from __future__ import annotations

from dataclasses import replace
from datetime import time

import pytest
import pytest_asyncio

from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import stub_expiry
from tests.test_fly_mid_entry import _run
from tests.test_iron_fly_alpaca import PA, _clean
from tests.test_iron_fly_sim import D, at

# The live entry rule on its real defaults (natural, no floor, no ladder), with the 15 s
# walk off: these tests pin the natural rule itself (the walk ends on it; see
# tests/test_fly_entry_walk.py).
NAT = replace(PA, **{f: getattr(IronFlyParams(), f) for f in (
    "entry_price_basis", "entry_min_credit", "entry_mid_tries", "entry_reprice_step",
    "max_entry_concession", "entry_max_tries")}, entry_fill_cutoff=time(9, 50),
    entry_walk_fraction=0.0)
SHORTS = ("C", 600), ("P", 600)
WINGS = ("C", 610), ("P", 590)


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


def _script(feed, steps, sizes=(7, 9)):
    """Shorts and wings by time: steps = [(from_time, short (bid, ask), wing (bid, ask))]."""
    def leg(kind):
        def q(t):
            cur = None
            for when, short, wing in steps:
                if t >= when:
                    cur = short if kind == "short" else wing
            return None if cur is None else (cur[0], cur[1], None, *sizes)
        return q
    for r, k in SHORTS:
        feed.overrides[feed.sym(D, r, k)] = leg("short")
    for r, k in WINGS:
        feed.overrides[feed.sym(D, r, k)] = leg("wing")


def _logs(monkeypatch):
    out = []
    from app.services import journal
    real = journal.log_event

    async def log_event(msg, **kw):
        out.append((msg, kw.get("data")))
        return await real(msg, **kw)
    monkeypatch.setattr(journal, "log_event", log_event)
    return out


def test_the_live_default_is_the_natural_price_with_no_floor():
    p = IronFlyParams()
    assert (p.entry_price_basis, p.entry_min_credit) == ("natural", None)
    assert IronFlyParams(entry_price_basis="bid").validate()
    assert IronFlyParams(entry_min_credit=-1).validate()


@pytest.mark.asyncio
async def test_the_first_order_goes_at_the_fresh_natural_credit_and_fills():
    s, seen, alp, _ = await _run(NAT)              # fake quotes: natural = mid - 0.08
    assert s["status"] in ("open", "settled"), s["reason"]
    assert len(seen) == 1 and seen[0]["limit"] == pytest.approx(seen[0]["mid"] - 0.08, abs=0.006)
    combos = [b for b in alp.bodies if b.get("order_class") == "mleg"]
    assert len(combos) == 1 and len(combos[0]["legs"]) == 4        # one complete 4-leg fly


@pytest.mark.asyncio
async def test_an_optional_min_credit_still_raises_the_limit_and_fills_there():
    """entry_min_credit (unset by default) is an optional minimum: set above the natural,
    the order rests there and fills once the natural reaches it."""

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # natural 3.76
                       (at(D, 9, 46), (2.02, 2.04), (0.10, 0.12))])   # natural 3.80
    s, seen, alp, _ = await _run(replace(NAT, entry_min_credit=3.80), prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert [x["limit"] for x in seen] == [3.80]                   # never below the minimum
    assert s["entry_time"] >= at(D, 9, 46)                        # filled when it got there


@pytest.mark.asyncio
async def test_a_one_cent_natural_move_resends_and_a_sub_cent_move_does_not():
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6                                   # nothing ever fills
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # 3.76
                       (at(D, 9, 46), (2.00, 2.03), (0.10, 0.12)),    # mid moves, natural not
                       (at(D, 9, 47), (2.01, 2.03), (0.10, 0.12))])   # natural 3.78
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76, 3.78]
    assert all(not x["earlier_open"] for x in seen)               # one combo at a time
    assert s["status"] == "skipped" and "natural credit" in s["reason"], s["reason"]


@pytest.mark.asyncio
async def test_each_try_logs_the_natural_the_mid_and_sizes_and_no_floor(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12))], sizes=(7, 9))
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    tries = [(m, d) for m, d in logs if m.startswith("entry try")]
    assert len(tries) == 1
    m, t = tries[0]
    assert "floor" not in m and "floor" not in t and t["stub_held"] is False
    assert t["min_credit"] is None
    assert t["natural"] == pytest.approx(3.76) and t["limit"] == pytest.approx(3.76)
    assert t["mid"] == pytest.approx(3.80)
    assert t["basis"] == "natural" and len(t["legs"]) == 4
    assert all((x["bid_size"], x["ask_size"]) == (7, 9) for x in t["legs"])


# --- the stub-at-signal guard (user 2026-12-10) ------------------------------------------
# Each leg stays inside max_leg_spread (0.15), but together they put the fly's natural
# 0.27 below its mid: shorts 1.95/2.09, wings 0.05/0.18 -> mid 3.81, natural 3.54.
STUB = ((1.95, 2.09), (0.05, 0.18))
CLEAN = ((2.00, 2.02), (0.10, 0.12))                  # mid 3.80, natural 3.76


async def _run_alerts(steps, monkeypatch):
    from tests.test_iron_fly_alpaca import _bound_fake, _runner
    from tests.test_iron_fly_sim import FakeFeed, SimClock, flat
    logs = _logs(monkeypatch)
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = await _bound_fake(clock, feed)
    _script(feed, [(t, short, wing) for t, (short, wing) in steps])
    alerts = []
    s = await _runner(clock, feed, alp, NAT, alerts=alerts).run_session(D)
    return s, alerts, logs, alp


@pytest.mark.asyncio
async def test_a_stub_at_the_signal_that_clears_within_ten_seconds_enters_on_the_clean_book(
        monkeypatch):
    s, alerts, logs, alp = await _run_alerts(
        [(at(D, 9, 0), STUB), (at(D, 9, 45, 4), CLEAN)], monkeypatch)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert at(D, 9, 45, 4) <= s["entry_time"] <= at(D, 9, 45, 10)
    waits = [m for m, d in logs if "waiting for the stub to clear" in m]
    assert len(waits) == 1 and "0.27 below the mid 3.81" in waits[0]
    tries = [d for m, d in logs if m.startswith("entry try")]
    assert tries[0]["limit"] == pytest.approx(3.76)        # priced at the CLEAN natural
    assert not [k for k, _ in alerts if k.endswith("_entry_stub")]


@pytest.mark.asyncio
async def test_a_stub_at_the_signal_never_skips_and_enters_when_it_clears_later(monkeypatch):
    """User 2026-12-15: the signal's stub guard never skips. Past the 10 s mark it alerts
    once and keeps re-reading with no order; the first order goes at the fresh natural
    once the book is clean (here 30 s after the signal)."""
    s, alerts, logs, alp = await _run_alerts(
        [(at(D, 9, 0), STUB), (at(D, 9, 45, 30), CLEAN)], monkeypatch)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["entry_time"] >= at(D, 9, 45, 30)
    tries = [d for m, d in logs if m.startswith("entry try")]
    assert tries[0]["limit"] == pytest.approx(3.76)
    stub_alerts = [m for k, m in alerts if k == "xsp_fly_entry_stub"]
    assert len(stub_alerts) == 1 and "still re-reading" in stub_alerts[0]


@pytest.mark.asyncio
async def test_a_stub_at_the_signal_that_never_clears_ends_unfilled_at_the_cutoff(
        monkeypatch):
    s, alerts, logs, alp = await _run_alerts([(at(D, 9, 0), STUB)], monkeypatch)
    assert s["status"] == "skipped", s["reason"]
    assert "09:50 ET entry cutoff" in s["reason"] and "stubbed from the signal" in s["reason"]
    assert "0.27 below the mid 3.81" in s["reason"]
    stub_alerts = [m for k, m in alerts if k == "xsp_fly_entry_stub"]
    assert len(stub_alerts) == 2                     # once at 10 s, once at the cutoff
    assert "still re-reading" in stub_alerts[0] and "no entry today" in stub_alerts[1]
    assert not [b for b in alp.bodies if b.get("order_class") == "mleg"]    # nothing sent


@pytest.mark.asyncio
async def test_a_passing_quote_miss_during_a_signal_stub_does_not_skip(monkeypatch):
    """At the end of the 120 s grace window, a moment with a missing leg quote keeps waiting
    (the stub already holds the entry), and it enters once clean."""
    s, alerts, logs, alp = await _run_alerts(
        [(at(D, 9, 0), STUB), (at(D, 9, 47), ((None, None), CLEAN[1])),
         (at(D, 9, 47, 5), CLEAN)], monkeypatch)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["entry_time"] >= at(D, 9, 47, 5)


@pytest.mark.asyncio
async def test_a_natural_falling_below_the_signal_value_is_followed_with_no_floor():
    """No floor (user 2026-12-15): the limit follows the live natural down past the
    signal's natural credit."""
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6                                   # keep it resting
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # signal natural 3.76
                       (at(D, 9, 46), (1.95, 2.02), (0.10, 0.12))])   # natural 3.66 later
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76, 3.66]


@pytest.mark.asyncio
async def test_a_natural_below_the_signal_value_fills_there():
    """The fake combo fills once its natural reaches the limit: here only after the
    limit follows the natural below the signal's value."""
    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # signal natural 3.76
                       (at(D, 9, 45, 1), (1.95, 2.02), (0.10, 0.12))])  # natural 3.66
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert seen[-1]["limit"] == pytest.approx(3.66)
    assert min(x["limit"] for x in seen) < 3.76


# --- the stub guard on every later try (user 2026-12-15) ----------------------------------
@pytest.mark.asyncio
async def test_a_stub_mid_entry_is_held_not_sent_and_the_resting_order_keeps_resting(
        monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6                                   # nothing ever fills
        _script(feed, [(at(D, 9, 0), *CLEAN),                         # 3.76: first order
                       (at(D, 9, 46), *STUB),                         # natural 3.54, mid 3.81
                       (at(D, 9, 47), (2.01, 2.03), (0.10, 0.12))])   # clean again: 3.78
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76, 3.78]     # never 3.54; no resend in the stub
    held = [m for m, d in logs if m.startswith("entry held for a stub")]
    cleared = [m for m, d in logs if m.startswith("entry stub cleared")]
    assert len(held) == 1 and "0.27 below the mid 3.81" in held[0]
    assert len(cleared) == 1


@pytest.mark.asyncio
async def test_a_stub_that_lasts_never_skips_before_the_cutoff():
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6
        _script(feed, [(at(D, 9, 0), *CLEAN), (at(D, 9, 46), *STUB)])
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76]          # nothing sent at the stub price
    assert s["status"] == "skipped", s["reason"]
    assert "09:50 ET entry cutoff" in s["reason"] and "held for a stub" in s["reason"]
    assert "stub quote at the signal" not in s["reason"]


@pytest.mark.asyncio
async def test_an_off_tick_natural_rounds_down_to_the_cent():
    """A natural between cents (a sub-penny quote) is rounded DOWN for the limit."""
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),      # signal natural 3.76
                       (at(D, 9, 46), (2.0125, 2.03), (0.10, 0.12))])  # natural 3.785
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76, 3.78]


@pytest.mark.asyncio
async def test_a_fill_during_a_stub_hold_is_booked_and_protected_at_once(monkeypatch):
    """CODE REVIEWER #136 S3: while the book is held for a stub, the resting order is
    still read every second; a fill on it is booked and the fly activated right away,
    not when the stub clears. The stub book here is still marketable for 3.76: shorts
    2.07/2.21, wings 0.05/0.18 -> natural 3.78, mid 4.05 (0.27 below: a stub)."""
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        alp.open_polls = 70                                   # fills ~70 s after sending
        _script(feed, [(at(D, 9, 0), *CLEAN),                 # 3.76: the first order
                       (at(D, 9, 46), (2.07, 2.21), (0.05, 0.18))])   # stub till the cutoff
    s, seen, alp, _ = await _run(replace(NAT, broker_stops=True), prep=prep)
    assert [x["limit"] for x in seen] == [3.76]               # nothing sent in the stub
    assert any(m.startswith("entry held for a stub") for m, d in logs)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["entry_time"] <= at(D, 9, 46, 30)                # booked during the hold
    assert all(l.get("stop_level") for l in s["legs"] if l["action"] == "SELL")
    stops = [b for b in alp.bodies if b.get("type") in ("stop", "stop_limit")]
    assert len(stops) == 2                                    # an Alpaca stop per short


@pytest.mark.asyncio
async def test_a_crash_during_a_signal_stub_resumes_the_wait_and_enters_when_clean(monkeypatch):
    """The stub wait is saved before any order (status "waiting", kind "stub"); a fresh
    runner after the crash resumes it and enters once the book is clean."""
    from app.strategies.iron_fly import store
    from tests.test_iron_fly_alpaca import _bound_fake, _crash_at, _runner
    from tests.test_iron_fly_sim import FakeFeed, SimClock, flat
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = await _bound_fake(clock, feed)
    _script(feed, [(at(D, 9, 0), *STUB), (at(D, 9, 50), *CLEAN)])
    r = _runner(clock, feed, alp, replace(NAT, entry_fill_cutoff=time(15, 0)))
    await _crash_at(r.run_session(D), clock, at(D, 9, 46))
    mid = await store.get_session(r.key, D)
    assert mid["status"] == "waiting" and mid["reconciliation"]["entry_waiting"]["kind"] == "stub"
    assert not [b for b in alp.bodies if b.get("order_class") == "mleg"]
    clock.t = at(D, 9, 48)
    s = await _runner(clock, feed, alp, replace(NAT, entry_fill_cutoff=time(15, 0))).run_session(D)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert s["entry_time"] >= at(D, 9, 50)


@pytest.mark.asyncio
async def test_a_crash_right_after_the_first_post_of_a_resumed_wait_is_cancelled_by_restart():
    """ADR-0010 condition 6 on a resumed wait: the row is "entering" with its legs before
    the first POST, so a crash right after it leaves an order the restart finds (by the
    day's legs / tsys- id) and cancels; the day ends failed, never re-entered."""
    from app.strategies.iron_fly import store
    from tests.test_iron_fly_alpaca import _bound_fake, _crash_at, _runner
    from tests.test_iron_fly_sim import FakeFeed, SimClock, flat
    P15 = replace(NAT, entry_fill_cutoff=time(15, 0))
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, flat(600.2))
    alp = await _bound_fake(clock, feed)
    alp.open_polls = 10 ** 6                                   # the order rests
    _script(feed, [(at(D, 9, 0), *STUB), (at(D, 9, 50), *CLEAN)])
    await _crash_at(_runner(clock, feed, alp, P15).run_session(D), clock, at(D, 9, 46))
    clock.t = at(D, 9, 48)                                     # resume, then crash after POST
    await _crash_at(_runner(clock, feed, alp, P15).run_session(D), clock, at(D, 9, 50, 1))
    combos = [o for o in alp.orders.values() if o["body"].get("order_class") == "mleg"]
    assert len(combos) == 1 and combos[0]["status"] == "new"
    assert combos[0]["client_order_id"].startswith("tsys-")     # app-owned
    mid = await store.get_session("xsp_iron_fly", D)
    assert mid["status"] == "entering" and mid["legs"]         # saved before the POST
    s = await _runner(clock, feed, alp, P15).run_session(D)    # the next restart
    assert combos[0]["status"] == "canceled"
    assert s["status"] == "failed" and "before any fill" in s["reason"], s["reason"]
