"""Iron fly entry (user rule 2026-12-08): every try is priced from the CURRENT mid credit:
tries 1-5 at the mid, try 6 at mid - 0.01, then mid - 0.02 held, re-priced to the fresh
mid each try until the entry deadline (09:45 + 120 s); never more than 0.02 below the
mid. Each try rests 1 s, then is cancelled and confirmed terminal before the next (one
combo at a time). Plus 09:44 quote priming, never more flies than sized, and the
over-fill halt. Fake Alpaca, simulated clock.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_mid.db ../.venv/bin/python -m pytest tests/test_fly_mid_entry.py
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
import pytest_asyncio

from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly.params import IronFlyParams
from tests import fly_fakes
from tests.fly_fakes import stub_expiry
from tests.test_iron_fly_alpaca import PA, _bound_fake, _clean, _runner
from tests.test_iron_fly_sim import D, FakeFeed, SimClock, at, flat

ROLES = ("short_call", "short_put", "long_call", "long_put")


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


def _watch(alp, clock, feed):
    """Record, for every combo sent: the sim time, its limit credit, the live mid credit
    at that instant, and whether every earlier combo was already terminal."""
    seen = []
    real = alp.submit

    async def submit(body, intent, qty):
        if body.get("order_class") == "mleg":
            quotes = {}
            for leg in body["legs"]:
                sym = next(s for s, (r, k, e) in feed.meta.items()
                           if fly_fakes.ac.occ_unpadded(fly_fakes.occ_for(e, r, k)) == leg["symbol"])
                q = feed.quote(sym)
                quotes[leg["side"], sym] = (q.bid, q.ask)
            sells = [v for (side, _), v in quotes.items() if side == "sell"]
            buys = [v for (side, _), v in quotes.items() if side == "buy"]
            mid = sum((b + a) / 2 for b, a in sells) - sum((b + a) / 2 for b, a in buys)
            earlier_open = [o["id"] for o in alp.orders.values()
                            if o["body"].get("order_class") == "mleg"
                            and o["status"] in ("new", "partially_filled")]
            seen.append({"t": clock.now(), "limit": -float(body["limit_price"]),
                         "mid": mid, "earlier_open": earlier_open})
        return await real(body, intent, qty)
    alp.submit = submit
    return seen


async def _run(params=PA, *, half_spread=0.02, path=None, prep=None):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, path or flat(600.2), half_spread=half_spread)
    alp = await _bound_fake(clock, feed)
    seen = _watch(alp, clock, feed)
    if prep:
        prep(clock, feed, alp)
    s = await _runner(clock, feed, alp, params).run_session(D)
    return s, seen, alp, feed


def test_defaults_are_the_user_decision():
    p = IronFlyParams()
    assert (p.entry_mid_tries, p.entry_reprice_step, p.max_entry_concession,
            p.entry_window_seconds, p.entry_reprice_seconds, p.entry_max_tries) == (
        5, 0.01, 0.02, 1.0, 0.0, None)
    assert [L.entry_concession(n, mid_tries=5, step=0.01, cap=0.02) for n in range(9)] == [
        0, 0, 0, 0, 0, 0.01, 0.02, 0.02, 0.02]
    assert not IronFlyParams(max_entry_concession=-0.1).validate() == []
    assert not IronFlyParams(entry_window_seconds=0).validate() == []
    assert not IronFlyParams(entry_mid_tries=-1).validate() == []


# The live rule on its real defaults (PA pins the earlier ladder for the runner tests).
PN = replace(PA, **{f: getattr(IronFlyParams(), f) for f in (
    "entry_mid_tries", "entry_reprice_step", "max_entry_concession", "entry_max_tries")})


def _exact(feed, *, short=(2.00, 2.01), wing=(0.10, 0.11), stale_until=None):
    """Pin the four rule legs' quotes. Default: mid credit 3.80, natural 3.78 (0.02 below
    the mid): the mid and mid - 0.01 rest unfilled, mid - 0.02 crosses."""
    legs = {feed.sym(D, "C", 600): short, feed.sym(D, "P", 600): short,
            feed.sym(D, "C", 610): wing, feed.sym(D, "P", 590): wing}
    for sym, (bid, ask) in legs.items():
        def q(t, bid=bid, ask=ask):
            if stale_until is not None and t < stale_until:
                return (bid, ask, t - timedelta(seconds=20))
            return (bid, ask)
        feed.overrides[sym] = q


@pytest.mark.asyncio
async def test_five_tries_at_the_mid_then_minus_0_01_then_minus_0_02():
    s, seen, alp, _ = await _run(PN, prep=lambda c, f, a: _exact(f))
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert [round(x["mid"] - x["limit"], 2) for x in seen] == [0, 0, 0, 0, 0, 0.01, 0.02]
    assert all(x["limit"] == pytest.approx(L.round_to_tick(x["mid"] - c, 0.01, "up"))
               for x, c in zip(seen, [0, 0, 0, 0, 0, 0.01, 0.02]))
    assert all(not x["earlier_open"] for x in seen)           # one combo at a time
    assert s["net_credit"] == pytest.approx(3.78)
    gaps = [(b["t"] - a["t"]).total_seconds() for a, b in zip(seen, seen[1:])]
    assert all(1.0 <= g <= 2.5 for g in gaps), gaps          # ~1 s per try + cancel-confirm


@pytest.mark.asyncio
async def test_holds_at_0_02_until_the_entry_deadline_and_never_concedes_more():
    # Natural 0.04 below the mid: nothing within 0.02 ever fills.
    s, seen, alp, _ = await _run(PN, prep=lambda c, f, a: _exact(f, short=(2.00, 2.02),
                                                                 wing=(0.10, 0.12)))
    assert s["status"] == "skipped" and s["contracts"] == 0
    assert "not filled within 0.02 of mid" in s["reason"], s["reason"]
    conc = [round(x["mid"] - x["limit"], 2) for x in seen]
    assert conc[:7] == [0, 0, 0, 0, 0, 0.01, 0.02] and set(conc[6:]) == {0.02}
    assert max(conc) <= 0.02 + 1e-9
    assert len(seen) > 20                                      # kept going, re-priced each try
    assert seen[-1]["t"] < at(D, 9, 47, 1)                     # stopped at the 120 s deadline
    assert all(not x["earlier_open"] for x in seen)
    assert all(o["status"] == "canceled" for o in alp.orders.values())


@pytest.mark.asyncio
async def test_each_try_is_priced_from_the_mid_at_that_moment():
    def path(t):
        start = at(D, 9, 45)
        return 600.2 + max(0.0, min((t - start).total_seconds(), 60.0)) * 0.01
    s, seen, _, _ = await _run(replace(PN, entry_max_tries=9), path=path)
    assert len(seen) == 9
    assert len({round(x["mid"], 4) for x in seen}) > 1               # the mid moved
    for n, x in enumerate(seen):
        want = L.entry_concession(n, mid_tries=5, step=0.01, cap=0.02)
        assert x["limit"] == pytest.approx(L.round_to_tick(x["mid"] - want, 0.01, "up"), abs=1e-9)


@pytest.mark.asyncio
async def test_drift_guard_is_off_by_default_and_tries_follow_the_mid():
    def prep(clock, feed, alp):
        sym = feed.sym(D, "C", 600)

        def short_call(t):
            if t < at(D, 9, 45, 3):
                return None
            feed.overrides.pop(sym)
            q = feed.quote(sym)
            feed.overrides[sym] = short_call
            return (round(q.bid - 0.50, 2), round(q.ask - 0.50, 2))
        feed.overrides[sym] = short_call
    assert IronFlyParams().entry_max_drift is None
    s, seen, _, _ = await _run(replace(PN, entry_max_tries=12), prep=prep)
    assert s["status"] == "skipped" and "credit moved away" not in s["reason"], s["reason"]
    assert len(seen) == 12                                    # kept repricing at the live mid
    late = [x for x in seen if x["t"] >= at(D, 9, 45, 3)]
    assert late and all(x["mid"] - x["limit"] <= 0.02 + 1e-9 for x in late)


@pytest.mark.asyncio
async def test_stops_chasing_when_the_mid_drifts_0_30_below_the_signal():
    def prep(clock, feed, alp):
        sym = feed.sym(D, "C", 600)

        def short_call(t):
            if t < at(D, 9, 45, 3):
                return None
            feed.overrides.pop(sym)
            q = feed.quote(sym)
            feed.overrides[sym] = short_call
            return (round(q.bid - 0.50, 2), round(q.ask - 0.50, 2))
        feed.overrides[sym] = short_call
    s, seen, _, _ = await _run(replace(PN, entry_max_drift=0.30), prep=prep)   # opt-in only
    assert s["status"] == "skipped", s["reason"]
    assert "credit moved away" in s["reason"], s["reason"]


@pytest.mark.asyncio
async def test_a_stale_leg_quote_waits_and_is_not_a_try_under_the_new_rule():
    s, seen, _, _ = await _run(PN, prep=lambda c, f, a: _exact(f, stale_until=at(D, 9, 45, 3)))
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert len(seen) == 7 and seen[0]["t"] >= at(D, 9, 45, 3)


@pytest.mark.asyncio
async def test_a_stale_leg_quote_waits_and_is_not_a_try():
    def prep(clock, feed, alp):
        sym = feed.sym(D, "P", 590)
        feed.overrides[sym] = (lambda t: (0.10, 0.12, t - timedelta(seconds=20))
                               if t < at(D, 9, 45, 3) else None)
    s, seen, _, _ = await _run(prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert len(seen) == 3                                   # the wait wasn't counted
    assert seen[0]["t"] >= at(D, 9, 45, 3)


@pytest.mark.asyncio
async def test_quotes_are_primed_at_0944_around_the_body():
    calls = []

    def prep(clock, feed, alp):
        real = feed.subscribe

        async def subscribe(symbols):
            calls.append((clock.now(), list(symbols)))
            await real(symbols)
        feed.subscribe = subscribe
    s, seen, _, feed = await _run(prep=prep)
    primed = [(t, syms) for t, syms in calls if at(D, 9, 44) <= t < at(D, 9, 45)
              and any(x.startswith(".") for x in syms)]
    assert primed, calls[:5]
    t, syms = primed[0]
    body = 600
    want = ({feed.sym(D, r, k) for r in "CP" for k in range(body - 2, body + 3)}
            | {feed.sym(D, "C", k) for k in range(body + 8, body + 13)}
            | {feed.sym(D, "P", k) for k in range(body - 12, body - 7)})
    assert set(syms) == want                                  # 20 symbols
    legs = {l["symbol"] for l in s["legs"]}
    assert legs <= set(syms)                                   # the rule legs were primed
    assert seen[0]["t"] == at(D, 9, 45)                         # no warm-up at 09:45


@pytest.mark.asyncio
async def test_priming_failure_never_blocks_entry():
    def prep(clock, feed, alp):
        real = feed.contracts
        state = {"n": 0}

        async def contracts(ticker, expiry):
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("chain lookup down at 09:44")
            return await real(ticker, expiry)
        feed.contracts = contracts
    s, seen, _, _ = await _run(prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert seen and seen[0]["t"] >= at(D, 9, 45)


@pytest.mark.asyncio
async def test_priming_off_keeps_the_old_path():
    s, seen, _, _ = await _run(params=replace(PA, prime_seconds_before=0))
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert len(seen) == 3


# --- replay of the real Alpaca entries -----------------------------------------------
# From Alpaca's own records of every XSP combo since 11-24 (GET /v2/orders): every first try
# at the mid missed (6 of 6, each resting ~4.5 s), and the smallest concession from the live
# mid that filled was 0.05. Per day, the concession at which the entry filled quickly:
#   11-25: 0.25   12-03: 0.05 (after 2.93 s; 0.10 assumed instant)   12-04: 0.10
#   12-07: 0.05   12-08: 0.05
# With the fake's natural that far below the mid and the market not moving toward us, the
# new rule (5x mid, -0.01, hold -0.02 to the deadline) fills on none of these days. Whether
# two minutes of re-pricing at -0.02 would fill on a live book is not in the data.
REPLAY = [("2026-11-25", 0.25), ("2026-12-03", 0.10), ("2026-12-04", 0.10),
          ("2026-12-07", 0.05), ("2026-12-08", 0.05)]


@pytest.mark.asyncio
@pytest.mark.parametrize("day,fill_at", REPLAY)
async def test_replay_of_past_alpaca_entries_under_the_0_02_hold(day, fill_at):
    s, seen, _, _ = await _run(PN, half_spread=round(fill_at / 4, 4))
    assert s["status"] == "skipped", (day, s["reason"])
    assert "not filled within 0.02 of mid" in s["reason"]
    assert max(round(x["mid"] - x["limit"], 2) for x in seen) <= 0.02
    assert seen[-1]["t"] < at(D, 9, 47, 1)


@pytest.mark.asyncio
async def test_a_book_within_0_02_fills_on_try_6_or_7():
    # 0.01 below the mid fills on try 6; 0.02 below on try 7 (about 8-10 s after 09:45).
    # Natural = mid - (half of each leg's spread, summed): shorts 0.01 wide and wings 0
    # wide put it 0.01 below; all four 0.01 wide put it 0.02 below.
    for wing, want in (((0.10, 0.10), 6), ((0.10, 0.11), 7)):
        await _clean()
        fly_fakes.reset()
        s, seen, _, _ = await _run(PN, prep=lambda c, f, a, w=wing: _exact(f, wing=w))
        assert s["status"] in ("open", "expiry_pending"), s["reason"]
        assert len(seen) == want, (wing, len(seen))
        assert (s["entry_time"] - at(D, 9, 45)).total_seconds() <= 12


@pytest.mark.asyncio
async def test_a_leg_that_widens_mid_entry_pauses_the_tries():
    # 09:45:01-09:45:06 the short put's spread widens to 0.30 (> max_leg_spread 0.15):
    # no combo goes out while it is wide, and the waits don't count as tries.
    def prep(clock, feed, alp):
        sym = feed.sym(D, "P", 600)

        def wide(t):
            if not at(D, 9, 45, 1) <= t < at(D, 9, 45, 6):
                return None
            feed.overrides.pop(sym)
            q = feed.quote(sym)
            feed.overrides[sym] = wide
            return (round(q.bid - 0.26, 2), q.ask)
        feed.overrides[sym] = wide
    s, seen, _, _ = await _run(prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert not any(at(D, 9, 45, 1) <= x["t"] < at(D, 9, 45, 6) for x in seen)
    assert len(seen) == 3


# --- never more flies than sized, even when a large order fills in pieces -------------
@pytest.mark.asyncio
async def test_partial_fills_at_different_prices_never_exceed_the_sized_quantity():
    from tests.test_iron_fly_alpaca import ex_for
    from tests.test_iron_fly_sim import make

    def path(t):                       # the spot drifts, so each piece fills at a new price
        return 600.2 + max(0.0, (t - at(D, 9, 45)).total_seconds()) * 0.25
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    alp.fill_cap = 4                    # Alpaca fills at most 4 flies of an order...
    alp.fill_once = True                # ...and nothing more of that order after a partial
    asked = []
    real = alp.submit

    async def submit(body, intent, qty):
        if body.get("order_class") == "mleg":
            asked.append(int(body["qty"]))
        return await real(body, intent, qty)
    alp.submit = submit
    s = await make(clock, feed, PA, executor=ex_for(clock, feed, alp),
                   equity=50_000).run_session(D)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    target = s["contracts"]
    assert target == 10
    entry = [f for f in s["fills"] if f["kind"] == "entry" and f["role"] == "short_call"]
    assert sum(f["qty"] for f in entry) == 10                    # exactly the sized flies
    assert len({f["price"] for f in entry}) > 1                   # filled in pieces, new prices
    # Every try asked only for what was still unfilled, never more: misses ask 10, then
    # each 4-fly piece shrinks the next ask (10 -> 6 -> 2).
    assert asked[-3:] == [10, 6, 2] and all(q <= 10 for q in asked)
    assert all(int(l["qty"]) == 10 for l in s["legs"])
    # The stop uses the size-weighted entry price of the pieces.
    sc = next(l for l in s["legs"] if l["role"] == "short_call")
    avg = sum(f["price"] * f["qty"] for f in entry) / 10
    assert sc["entry_price"] == pytest.approx(avg)


@pytest.mark.asyncio
async def test_an_over_fill_report_halts_instead_of_trading_extra_flies():
    def prep(clock, feed, alp):
        real = alp._try_fill

        def over(o):                     # Alpaca reports one more fly than the order asked
            real(o)
            if int(o["filled_qty"]) and o["body"].get("order_class") == "mleg":
                o["filled_qty"] = str(int(o["body"]["qty"]) + 1)
                for leg in o["legs"]:
                    leg["filled_qty"] = o["filled_qty"]
        alp._try_fill = over
    s, seen, _, _ = await _run(prep=prep)
    assert s["status"] == "error" and "over the sized" in s["reason"], s["reason"]


@pytest.mark.asyncio
async def test_a_429_on_cancel_is_retried_never_treated_as_an_outcome(monkeypatch):
    from app.broker import alpaca_client as ac
    from app.strategies.iron_fly import alpaca_executor as ax
    calls, waits = [], []

    async def request(method, path, **kw):
        calls.append((method, path))
        if len(calls) <= 2:
            raise ac.AlpacaError(429, "rate limit exceeded")
        return None

    async def no_sleep(s):
        waits.append(s)
    monkeypatch.setattr(ax.ac, "request", request)
    monkeypatch.setattr(ax.asyncio, "sleep", no_sleep)
    await ax.AlpacaPort("xsp_iron_fly").cancel("abc")
    assert calls == [("DELETE", "/v2/orders/abc")] * 3 and waits == [0.5, 1.0]
    # A 422 (already filled/cancelled) is not retried.
    calls.clear()

    async def filled(method, path, **kw):
        calls.append(method)
        raise ac.AlpacaError(422, "order is already in \"filled\" state")
    monkeypatch.setattr(ax.ac, "request", filled)
    await ax.AlpacaPort("xsp_iron_fly").cancel("abc")
    assert calls == ["DELETE"]
