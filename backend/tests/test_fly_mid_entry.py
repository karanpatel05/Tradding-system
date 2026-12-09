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
from datetime import time, timedelta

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


def test_defaults_are_the_users_final_rule():
    p = IronFlyParams()
    assert (p.entry_mid_tries, p.entry_reprice_step, p.max_entry_concession) == (0, 0.0, 0.0)
    assert (p.entry_window_seconds, p.entry_max_tries, p.entry_fill_cutoff) == (
        1.0, None, time(15, 0))
    assert (p.completion_mid_tries, p.completion_marketable_seconds) == (5, 60.0)
    assert p.stop_close_at_mid is False and IronFlyParams.for_xsp().stop_close_at_mid is True
    assert IronFlyParams.for_spy().max_entry_concession == 0.10      # archived SPY keeps its ladder
    assert all(L.entry_concession(n, mid_tries=0, step=0.0, cap=0.0) == 0 for n in range(50))
    assert not IronFlyParams(max_entry_concession=-0.1).validate() == []
    assert not IronFlyParams(entry_window_seconds=0).validate() == []


# The live rule on its real defaults (PA pins the earlier ladder for the runner tests).
# A short entry cutoff keeps the "never fills at the mid" cases quick in sim time.
PN = replace(PA, **{f: getattr(IronFlyParams(), f) for f in (
    "entry_mid_tries", "entry_reprice_step", "max_entry_concession", "entry_max_tries")},
    entry_fill_cutoff=time(9, 50))


def _exact(feed, *, short=(2.00, 2.01), wing=(0.10, 0.11), stale_until=None, after=None):
    """Pin the four rule legs' quotes (from ``after``, if given). Default: mid credit 3.80,
    natural 3.78. Zero-width quotes put the natural AT the mid."""
    legs = {feed.sym(D, "C", 600): short, feed.sym(D, "P", 600): short,
            feed.sym(D, "C", 610): wing, feed.sym(D, "P", 590): wing}
    for sym, (bid, ask) in legs.items():
        def q(t, bid=bid, ask=ask):
            if after is not None and t < after:
                return None
            if stale_until is not None and t < stale_until:
                return (bid, ask, t - timedelta(seconds=20))
            return (bid, ask)
        feed.overrides[sym] = q


@pytest.mark.asyncio
async def test_a_book_at_the_mid_fills_on_the_first_order_at_the_exact_mid():
    s, seen, alp, _ = await _run(PN, prep=lambda c, f, a: _exact(f, short=(2.00, 2.00),
                                                                 wing=(0.10, 0.10)))
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert len(seen) == 1 and seen[0]["limit"] == pytest.approx(3.80)   # the exact mid
    assert s["net_credit"] == pytest.approx(3.80)
    assert (s["entry_time"] - at(D, 9, 45)).total_seconds() <= 2


@pytest.mark.asyncio
async def test_rests_at_the_mid_and_never_concedes_resending_only_when_the_mid_moves():
    # A steady book 0.02 wide of the mid: one order, left resting at the mid, never moved,
    # until the cutoff (09:50 here; 15:00 live).
    s, seen, alp, _ = await _run(PN, prep=lambda c, f, a: _exact(f))
    assert s["status"] == "skipped" and s["contracts"] == 0
    assert "not filled by the 09:50 ET entry cutoff" in s["reason"], s["reason"]
    assert len(seen) == 1 and seen[0]["limit"] == pytest.approx(3.80)  # no concession
    assert all(o["status"] == "canceled" for o in alp.orders.values())  # cancel-confirmed


@pytest.mark.asyncio
async def test_a_moving_mid_is_followed_with_a_resend_each_time_it_moves_a_cent():
    def path(t):
        start = at(D, 9, 45)
        return 600.2 + max(0.0, min((t - start).total_seconds(), 120.0)) * 0.01
    s, seen, _, _ = await _run(PN, path=path)
    assert len(seen) >= 3                                            # it re-priced
    for x in seen:
        assert x["limit"] == pytest.approx(L.round_to_tick(x["mid"], 0.01, "up"))
    assert all(not x["earlier_open"] for x in seen)                  # one combo at a time
    assert all(abs(b["limit"] - a["limit"]) >= 0.01 - 1e-9 for a, b in zip(seen, seen[1:]))


@pytest.mark.asyncio
async def test_retries_until_filled_when_the_book_later_comes_to_the_mid():
    # 0.02 wide until 09:47, then zero-width at the same mid: the resting order fills.
    def prep(clock, feed, alp):
        _exact(feed)
        late = {feed.sym(D, "C", 600): (2.005, 2.005), feed.sym(D, "P", 600): (2.005, 2.005),
                feed.sym(D, "C", 610): (0.105, 0.105), feed.sym(D, "P", 590): (0.105, 0.105)}
        for sym, (bid, ask) in late.items():
            early = feed.overrides[sym]
            feed.overrides[sym] = (lambda t, e=early, b=bid, a=ask:
                                   (b, a) if t >= at(D, 9, 47) else e(t))
    s, seen, _, _ = await _run(PN, prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert s["net_credit"] == pytest.approx(3.80) and s["entry_time"] >= at(D, 9, 47)
    assert len(seen) == 1                         # the same order rested until it filled


@pytest.mark.asyncio
async def test_the_quantity_stays_as_sized_when_the_credit_shrinks():
    from tests.test_iron_fly_alpaca import ex_for
    from tests.test_iron_fly_sim import make

    def path(t):                                   # spot runs away: the fly's credit shrinks
        return 600.2 + max(0.0, (t - at(D, 9, 45)).total_seconds()) * 0.05
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, path)
    alp = await _bound_fake(clock, feed)
    asked = []
    real = alp.submit

    async def submit(body, intent, qty):
        if body.get("order_class") == "mleg":
            asked.append(int(body["qty"]))
        return await real(body, intent, qty)
    alp.submit = submit
    s = await make(clock, feed, replace(PN, entry_fill_cutoff=time(9, 47)),
                   executor=ex_for(clock, feed, alp), equity=50_000).run_session(D)
    assert asked and set(asked) == {10}            # never re-cut below the 09:45 size


@pytest.mark.asyncio
async def test_a_429_on_a_resend_backs_off_and_keeps_the_entry_going():
    def prep(clock, feed, alp):
        _exact(feed, short=(2.00, 2.00), wing=(0.10, 0.10))
        real, n = alp.submit, {"k": 0}

        async def submit(body, intent, qty):
            if body.get("order_class") == "mleg" and n["k"] < 2:
                n["k"] += 1
                alp.bodies.append(body)
                return {"transmitted": False, "detail": "rejected by Alpaca: rate limit exceeded"}
            return await real(body, intent, qty)
        alp.submit = submit
    s, seen, alp, _ = await _run(PN, prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]   # not ended by the 429s
    combos = [b for b in alp.bodies if b.get("order_class") == "mleg"]
    assert len(combos) == 3                     # 2 refused, the 3rd placed and filled
    assert len([o for o in alp.orders.values()
                if o["body"].get("order_class") == "mleg"]) == 1


@pytest.mark.asyncio
async def test_an_ambiguous_post_is_adopted_by_its_client_id_never_doubled():
    def prep(clock, feed, alp):
        _exact(feed, short=(2.00, 2.00), wing=(0.10, 0.10))
        alp.unknown = True                       # the POST's reply is lost; the order landed

        real = alp.submit

        async def submit(body, intent, qty):
            out = await real(body, intent, qty)
            alp.unknown = False                  # only the first reply is lost
            return out
        alp.submit = submit
    s, seen, alp, _ = await _run(PN, prep=prep)
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    combos = [o for o in alp.orders.values() if o["body"].get("order_class") == "mleg"]
    assert len(combos) == 1                      # adopted, never sent again
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_drift_guard_is_off_by_default_and_opt_in_stops_chasing():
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
    s, _, _, _ = await _run(PN, prep=prep)
    assert "credit moved away" not in s["reason"], s["reason"]
    await _clean()
    fly_fakes.reset()
    s, _, _, _ = await _run(replace(PN, entry_max_drift=0.30), prep=prep)
    assert "credit moved away" in s["reason"], s["reason"]


@pytest.mark.asyncio
async def test_a_stale_leg_quote_waits_under_the_final_rule():
    s, seen, _, _ = await _run(PN, prep=lambda c, f, a: _exact(
        f, short=(2.00, 2.00), wing=(0.10, 0.10), stale_until=at(D, 9, 45, 3)))
    assert s["status"] in ("open", "expiry_pending"), s["reason"]
    assert len(seen) == 1 and seen[0]["t"] >= at(D, 9, 45, 3)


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
# With the fake's natural that far below the mid and the book never coming to the mid, the
# final rule (rest at the exact mid until 15:00) fills on none of these days. Whether a
# live book reaches the mid at some point before 15:00 is not in the data.
REPLAY = [("2026-11-25", 0.25), ("2026-12-03", 0.10), ("2026-12-04", 0.10),
          ("2026-12-07", 0.05), ("2026-12-08", 0.05)]


@pytest.mark.asyncio
@pytest.mark.parametrize("day,fill_at", REPLAY)
async def test_replay_of_past_alpaca_entries_at_the_exact_mid(day, fill_at):
    s, seen, _, _ = await _run(PN, half_spread=round(fill_at / 4, 4))
    assert s["status"] == "skipped", (day, s["reason"])
    assert "entry cutoff" in s["reason"]
    assert all(x["limit"] == pytest.approx(L.round_to_tick(x["mid"], 0.01, "up")) for x in seen)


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
