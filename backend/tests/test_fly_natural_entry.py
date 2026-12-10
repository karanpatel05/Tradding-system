"""XSP iron fly entry, user rule 2026-12-10: each try is priced at the FRESH natural credit
of the 4-leg fly (short call bid + short put bid - long call ask - long put ask), never
below the floor (entry_min_credit, else the natural credit at the signal, which the
sizing's max loss assumed). Same 1 s re-read and 1-cent-move resend, same quantity, every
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

# The live entry rule on its real defaults (natural, floor = signal natural, no ladder).
NAT = replace(PA, **{f: getattr(IronFlyParams(), f) for f in (
    "entry_price_basis", "entry_min_credit", "entry_mid_tries", "entry_reprice_step",
    "max_entry_concession", "entry_max_tries")}, entry_fill_cutoff=time(9, 50))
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


def test_the_live_default_is_the_natural_price_floored_at_the_signal():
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
async def test_the_floor_holds_when_the_natural_is_below_it_then_fills_there(monkeypatch):
    """With a floor above the natural, the order rests at the floor (never chases lower)
    and fills once the natural reaches it; the rest-at-floor is logged (once each way)."""
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # natural 3.76
                       (at(D, 9, 46), (2.02, 2.04), (0.10, 0.12))])   # natural 3.80
    s, seen, alp, _ = await _run(replace(NAT, entry_min_credit=3.80), prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    assert [x["limit"] for x in seen] == [3.80]                   # never below the floor
    assert s["entry_time"] >= at(D, 9, 46)                        # filled when it got there
    # Logged once when it starts (not every second); here the resting order filled the
    # moment the natural reached the floor, so no "no longer held" line follows.
    held = [m for m, d in logs if m.startswith("entry resting at the floor 3.80")]
    assert len(held) == 1
    tries = [m for m, d in logs if m.startswith("entry try")]
    assert tries and "[held at the floor]" in tries[0]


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
async def test_the_default_floor_is_the_signals_natural_and_each_try_logs_sizes(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12))], sizes=(7, 9))
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert s["status"] in ("open", "settled"), s["reason"]
    signal = next(d for m, d in logs if d and "natural_credit" in d)
    tries = [d for m, d in logs if m.startswith("entry try")]
    assert len(tries) == 1
    t = tries[0]
    assert t["floor"] == pytest.approx(signal["natural_credit"]) == pytest.approx(3.76)
    assert t["natural"] == pytest.approx(3.76) and t["limit"] == pytest.approx(3.76)
    assert t["basis"] == "natural" and len(t["legs"]) == 4
    assert all((x["bid_size"], x["ask_size"]) == (7, 9) for x in t["legs"])


@pytest.mark.asyncio
async def test_leaving_the_floor_without_a_fill_is_logged_once(monkeypatch):
    logs = _logs(monkeypatch)

    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6                                   # nothing ever fills
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # natural 3.76
                       (at(D, 9, 46), (2.02, 2.04), (0.10, 0.12))])   # natural 3.80
    s, seen, alp, _ = await _run(replace(NAT, entry_min_credit=3.80), prep=prep)
    held = [m for m, d in logs if m.startswith("entry resting at the floor 3.80")]
    back = [m for m, d in logs if m.startswith("entry no longer held at the floor")]
    assert len(held) == 1 and len(back) == 1
    assert [x["limit"] for x in seen] == [3.80]           # limit unchanged: no resend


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
    assert tries[0]["floor"] == pytest.approx(3.76)        # floored at the CLEAN natural
    assert not [k for k, _ in alerts if k.endswith("_entry_stub")]


@pytest.mark.asyncio
async def test_a_stub_that_persists_skips_the_day_with_a_log_and_an_alert(monkeypatch):
    s, alerts, logs, alp = await _run_alerts([(at(D, 9, 0), STUB)], monkeypatch)
    assert s["status"] == "skipped" and "stub quote at the signal" in s["reason"], s["reason"]
    assert "0.27 below the mid 3.81" in s["reason"] and "for 10s" in s["reason"]
    stub_alerts = [m for k, m in alerts if k == "xsp_fly_entry_stub"]
    assert len(stub_alerts) == 1 and "no entry today" in stub_alerts[0]
    assert not [b for b in alp.bodies if b.get("order_class") == "mleg"]    # nothing sent


@pytest.mark.asyncio
async def test_a_min_credit_setting_below_the_signal_natural_never_lowers_the_floor():
    """The user's floor is the signal's natural (the max loss the sizing assumed):
    entry_min_credit can only raise it."""
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6                                   # keep it resting
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),     # signal natural 3.76
                       (at(D, 9, 46), (1.95, 2.02), (0.10, 0.12))])   # natural 3.66 later
    s, seen, alp, _ = await _run(replace(NAT, entry_min_credit=3.00), prep=prep)
    assert [x["limit"] for x in seen] == [3.76]           # never 3.66 / 3.00


@pytest.mark.asyncio
async def test_an_off_tick_natural_rounds_down_to_the_cent():
    """A natural between cents (a sub-penny quote) is rounded DOWN for the limit (and the
    floor, the signal's natural, UP: it never accepts less than the signal's natural)."""
    def prep(clock, feed, alp):
        alp.open_polls = 10 ** 6
        _script(feed, [(at(D, 9, 0), (2.00, 2.02), (0.10, 0.12)),      # signal natural 3.76
                       (at(D, 9, 46), (2.0125, 2.03), (0.10, 0.12))])  # natural 3.785
    s, seen, alp, _ = await _run(NAT, prep=prep)
    assert [x["limit"] for x in seen] == [3.76, 3.78]
