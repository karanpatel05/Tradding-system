"""XSP settlement true-up (user 2026-12-18): a day booked at the app's 16:01 index read
is re-booked to Alpaca's official cash settlement (OPCSH, XSP_px in its description)
once it posts the next morning. Fake Alpaca, simulated clock; the account activities
are scripted in the exact shape Alpaca returned for 2026-12-17.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_st.db ../.venv/bin/python -m pytest tests/test_xsp_settlement_trueup.py
"""
from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.broker.alpaca_client import occ_unpadded
from app.db.base import session_scope
from app.db.models import TradeRecord
from app.strategies.iron_fly import store
from app.strategies.iron_fly.alpaca_executor import occ
from tests import fly_fakes
from tests.fly_fakes import FakeAlpaca, stub_expiry
from tests.test_iron_fly_alpaca import KEY, PA, _bound_fake, _clean, _runner
from tests.test_iron_fly_sim import D, FakeFeed, SimClock, at, ramp

NEXT = D.replace(day=D.day + 1)


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()
    stub_expiry(monkeypatch)
    await _clean()
    yield
    await _clean()


async def _settled_itm_day(equity: float = 5000.0):
    """A day whose short call settles in the money: XSP drifts to 602.30 into the bell
    (the app's 16:01 read), short call 600 -> intrinsic 2.30."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 602.3))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PA, equity=equity).run_session(D)
    assert s["status"] == "settled" and s["settlement_price"] == pytest.approx(602.3)
    assert s["reconciliation"]["settlement"] == {"app_px": pytest.approx(602.3),
                                                 "status": "provisional"}
    return s, clock, feed, alp


def _leg(s, role):
    return next(l for l in s["legs"] if l["role"] == role)


def _rows(s, px, *, cash_for=None, skip=()):
    """Alpaca's next-morning rows for the day's settled legs (2026-12-17 shapes)."""
    out = []
    for f in [f for f in s["fills"] if f["kind"] == "settle"]:
        leg = _leg(s, f["role"])
        sym = occ_unpadded(occ(leg))
        if f["role"] in skip:
            continue
        k, right = float(leg["strike"]), leg["right"]
        iv = max(0.0, (px - k) if right == "C" else (k - px))
        q = int(f["qty"])
        sign = 1 if leg["action"] == "BUY" else -1
        if iv > 0:
            cash = cash_for if cash_for is not None else round(sign * iv * 100 * q, 2)
            out.append({"id": f"x::{sym}:c", "activity_type": "OPCSH", "date": D.isoformat(),
                        "net_amount": f"{cash:g}", "symbol": sym, "status": "executed",
                        "description": f"exercise ((XSP_px={px:g})-(strike={k:g}))*(mult=100)"
                                       f"*(qty={q})"})
            out.append({"id": f"x::{sym}:e", "activity_type": "OPASN" if sign < 0 else "OPEXC",
                        "date": D.isoformat(), "net_amount": "0", "symbol": sym,
                        "qty": str(-sign * q), "status": "executed"})
        else:
            out.append({"id": f"x::{sym}:x", "activity_type": "OPEXP", "date": D.isoformat(),
                        "net_amount": "0", "symbol": sym, "qty": str(-sign * q),
                        "status": "executed"})
    return out


def _activities(monkeypatch, rows, calls=None):
    """Scripted Alpaca activities. Honours the query window like Alpaca does on paper:
    a row whose ``date`` is D is only returned for a window covering D + 1 (the known
    off-by-one), so a window that is too narrow finds nothing."""
    from datetime import date as _date, timedelta as _td
    from app.broker import activities

    async def fake(types=("FILL", "FEE"), *, on=None, after=None, until=None):
        if calls is not None:
            calls.append((types, after, until))
        out = []
        for r in rows:
            eff = _date.fromisoformat(r["date"]) + _td(days=r.get("_eff", 1))
            if (after is None or after < eff) and (until is None or eff <= until):
                out.append(r)
        return out
    monkeypatch.setattr(activities, "account_activities", fake)


async def _trade_pnls():
    async with session_scope() as db:
        trs = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY))).scalars().all()
    return {t.symbol: t.pnl for t in trs}


@pytest.mark.asyncio
async def test_an_itm_day_is_trued_up_to_alpacas_official_settlement(monkeypatch):
    """The 2026-12-17 case in miniature: booked at the app's 602.30, Alpaca settled at
    602.28: the short call paid 0.02 less per contract."""
    s, clock, feed, alp = await _settled_itm_day()
    sc = _leg(s, "short_call")
    q = sum(int(f["qty"]) for f in s["fills"] if f["kind"] == "settle"
            and f["role"] == "short_call")
    before_pnl, before_leg = s["realized_pnl"], sc["pnl"]
    calls = []
    _activities(monkeypatch, _rows(s, 602.28), calls)
    clock.t = at(NEXT, 8, 0)
    r = _runner(clock, feed, alp, PA)
    await r.recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    adj = round(0.02 * 100 * q, 2)                              # short: +$2 per contract
    assert t["settlement_price"] == pytest.approx(602.28)
    assert t["realized_pnl"] == pytest.approx(before_pnl + adj)
    assert _leg(t, "short_call")["pnl"] == pytest.approx(before_leg + adj)
    assert _leg(t, "short_call")["exit_price"] == pytest.approx(2.28)
    st = t["reconciliation"]["settlement"]
    assert (st["status"], st["broker_px"], st["app_px"]) == ("adjusted", 602.28, 602.3)
    assert st["adjustment"] == pytest.approx(adj)
    pnls = await _trade_pnls()
    assert pnls[occ_unpadded(occ(sc))] == pytest.approx(before_leg + adj)
    # The query window covers Alpaca's off-by-one date (rows filtered on their own date).
    (types, after, until), = calls
    assert "OPCSH" in types and after < D < until
    # A second pass is a no-op.
    await r.recover_stale(NEXT)
    again = await store.get_session(KEY, D)
    assert again["realized_pnl"] == pytest.approx(t["realized_pnl"])


@pytest.mark.asyncio
async def test_not_posted_yet_stays_provisional(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, [])
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    assert t["reconciliation"]["settlement"]["status"] == "provisional"
    assert t["realized_pnl"] == pytest.approx(s["realized_pnl"])


@pytest.mark.asyncio
async def test_never_trued_up_on_the_same_day(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, _rows(s, 602.28))
    await _runner(clock, feed, alp, PA).recover_stale(D)
    t = await store.get_session(KEY, D)
    assert t["reconciliation"]["settlement"]["status"] == "provisional"


@pytest.mark.asyncio
async def test_a_matching_settlement_is_confirmed_unchanged(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, _rows(s, 602.3))
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "confirmed" and st["adjustment"] == 0
    assert t["realized_pnl"] == pytest.approx(s["realized_pnl"])


@pytest.mark.asyncio
async def test_cash_that_does_not_match_its_xsp_px_is_flagged_not_booked(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, _rows(s, 602.28, cash_for=-1.0))
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "ambiguous" and "!=" in st["why"] and "intrinsic" in st["why"]
    assert t["realized_pnl"] == pytest.approx(s["realized_pnl"])


@pytest.mark.asyncio
async def test_cash_booked_but_alpaca_says_expired_is_a_mismatch(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, _rows(s, 600.0))       # every leg OTM at Alpaca: all OPEXP
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    assert t["reconciliation"]["settlement"]["status"] == "mismatch"
    assert t["realized_pnl"] == pytest.approx(s["realized_pnl"])


@pytest.mark.asyncio
async def test_a_partly_posted_otm_day_waits_for_every_leg(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 600.0))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PA).run_session(D)
    rows = _rows(s, 600.0)
    _activities(monkeypatch, rows[:-1])
    clock.t = at(NEXT, 8, 0)
    r = _runner(clock, feed, alp, PA)
    await r.recover_stale(NEXT)
    assert (await store.get_session(KEY, D))["reconciliation"]["settlement"]["status"] \
        == "provisional"
    _activities(monkeypatch, rows)
    await r.recover_stale(NEXT)
    st = (await store.get_session(KEY, D))["reconciliation"]["settlement"]
    assert st["status"] == "confirmed" and st["broker_px"] is None


@pytest.mark.asyncio
async def test_days_before_the_trueup_need_the_since_setting(monkeypatch):
    """A day settled before this change has no settlement mark: untouched unless
    settlement_trueup_since covers it (the 2026-12-17 repair path)."""
    s, clock, feed, alp = await _settled_itm_day()
    rec = dict(s["reconciliation"])
    rec.pop("settlement")
    s["reconciliation"] = rec
    await store.save(s)
    _activities(monkeypatch, _rows(s, 602.28))
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    assert "settlement" not in (await store.get_session(KEY, D))["reconciliation"]
    await _runner(clock, feed, alp, replace(PA, settlement_trueup_since=D)).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


def test_the_since_setting_flows_from_settings():
    from app.config import Settings
    from app.strategies.iron_fly.params import IronFlyParams
    assert IronFlyParams.for_xsp(Settings()).settlement_trueup_since is None
    p = IronFlyParams.for_xsp(Settings(xsp_fly_settlement_trueup_since="2026-12-17"))
    assert str(p.settlement_trueup_since) == "2026-12-17"


def test_the_12_17_description_parses():
    from app.strategies.iron_fly.runner import _SETTLE_PX
    m = _SETTLE_PX.search("exercise ((XSP_px=719.66)-(strike=719))*(mult=100)*(qty=12)")
    assert m and float(m.group(1)) == 719.66


@pytest.mark.asyncio
async def test_rows_dated_another_day_are_ignored(monkeypatch):
    """The window read can return rows dated another day: only the session's own date
    counts (a stray row with a different value must not make it ambiguous)."""
    s, clock, feed, alp = await _settled_itm_day()
    stray = [dict(r, date=NEXT.isoformat(), id=r["id"] + "-n",
                  description=r["description"].replace("602.28", "601.5"))
             for r in _rows(s, 602.28) if r["activity_type"] == "OPCSH"]
    _activities(monkeypatch, _rows(s, 602.28) + stray)
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    st = (await store.get_session(KEY, D))["reconciliation"]["settlement"]
    assert st["status"] == "adjusted" and st["broker_px"] == 602.28


@pytest.mark.asyncio
async def test_the_2026_12_17_case_long_call_719_booked_719_68_alpaca_719_66_minus_24(
        monkeypatch):
    """12-17 exactly: body 709 (wings 719C / 699P) x12; XSP rallies, the short call is
    stopped intraday, and at the bell the app reads 719.68: the long 719 call is booked
    at 0.68 (12 x 100 x 0.68 = $816). Alpaca's OPCSH settled it at XSP_px 719.66 for
    $792 (the verbatim row): the true-up books -$24, with the audit."""
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 10, 0), at(D, 15, 55), 709.0, 719.68)
    feed = FakeFeed(clock, path)
    alp = FakeAlpaca(feed)                 # strikes around 709 (not the 600 fixture)
    s = await _runner(clock, feed, alp, PA, equity=36_000).run_session(D)
    assert s["status"] == "settled" and s["body_strike"] == 709.0
    lc = _leg(s, "long_call")
    assert (lc["strike"], int(lc["qty"])) == (719.0, 12)
    assert _leg(s, "short_call")["status"] == "stopped"
    settle = [f for f in s["fills"] if f["kind"] == "settle" and f["role"] == "long_call"]
    assert settle[0]["price"] == pytest.approx(0.68) and int(settle[0]["qty"]) == 12
    before, before_leg = s["realized_pnl"], lc["pnl"]
    sym = occ_unpadded(occ(lc))
    rows = [
        {"id": "20261217000000000::ea9e393f", "activity_type": "OPCSH", "date": D.isoformat(),
         "created_at": "2026-12-18T02:01:26.957591Z", "net_amount": "792",
         "description": "exercise ((XSP_px=719.66)-(strike=719))*(mult=100)*(qty=12)",
         "symbol": sym, "cusip": sym, "status": "executed", "group_id": "g1",
         "currency": "USD"},
        {"id": "20261217000000000::9e2d6f94", "activity_type": "OPEXC", "date": D.isoformat(),
         "net_amount": "0", "description": "Options Exercise", "symbol": sym,
         "qty": "-12", "status": "executed", "group_id": "g1", "currency": "USD"},
    ] + [r for r in _rows(s, 719.66) if r["activity_type"] == "OPEXP"]
    _activities(monkeypatch, rows)
    clock.t = at(NEXT, 8, 0)
    await _runner(clock, feed, alp, PA).recover_stale(NEXT)
    t = await store.get_session(KEY, D)
    assert t["realized_pnl"] == pytest.approx(before - 24.0)
    assert _leg(t, "long_call")["pnl"] == pytest.approx(before_leg - 24.0)
    assert _leg(t, "long_call")["exit_price"] == pytest.approx(0.66)
    assert t["settlement_price"] == pytest.approx(719.66)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "adjusted" and st["adjustment"] == pytest.approx(-24.0)
    assert st["app_px"] == pytest.approx(719.68) and st["broker_px"] == 719.66 and st["at"]
    assert (await _trade_pnls())[sym] == pytest.approx(before_leg - 24.0)


# --- CODE REVIEWER #165 -----------------------------------------------------------------
async def _pass(monkeypatch, s, rows, clock, feed, alp, *, params=PA, today=NEXT, alerts=None,
                calls=None):
    _activities(monkeypatch, rows, calls)
    clock.t = at(today, 8, 0)
    r = _runner(clock, feed, alp, params, **({"alerts": alerts} if alerts is not None else {}))
    await r.recover_stale(today)
    return await store.get_session(KEY, D), r


@pytest.mark.asyncio
async def test_one_legs_cash_alone_is_not_enough_every_settled_leg_must_post(monkeypatch):
    """Blocking #2a: only the short call's OPCSH posted (the other legs' OPEXP not yet):
    stays provisional, nothing booked."""
    s, clock, feed, alp = await _settled_itm_day()
    rows = [r for r in _rows(s, 602.28) if r["activity_type"] in ("OPCSH", "OPASN")]
    t, _ = await _pass(monkeypatch, s, rows, clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "provisional"
    assert t["realized_pnl"] == pytest.approx(s["realized_pnl"])


@pytest.mark.asyncio
async def test_wrong_sign_cash_is_ambiguous(monkeypatch):
    """Blocking #2b: a credit where a debit is due (short call assigned) never passes."""
    s, clock, feed, alp = await _settled_itm_day()
    q = sum(int(f["qty"]) for f in s["fills"] if f["kind"] == "settle"
            and f["role"] == "short_call")
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28, cash_for=2.28 * 100 * q),
                       clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "ambiguous"


@pytest.mark.asyncio
async def test_a_duplicated_opcsh_is_ambiguous(monkeypatch):
    """Blocking #2c: two OPCSH rows (different ids) each with the full cash."""
    s, clock, feed, alp = await _settled_itm_day()
    rows = _rows(s, 602.28)
    dup = [dict(r, id=r["id"] + "-dup") for r in rows if r["activity_type"] == "OPCSH"]
    t, _ = await _pass(monkeypatch, s, rows + dup, clock, feed, alp)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "ambiguous" and "cash" in st["why"]


@pytest.mark.asyncio
async def test_disagreeing_or_missing_xsp_px_is_ambiguous(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    rows = _rows(s, 602.28)
    bad = [dict(r, description="exercise without the value") if r["activity_type"] == "OPCSH"
           else r for r in rows]
    t, _ = await _pass(monkeypatch, s, bad, clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "ambiguous"
    assert "no XSP_px" in t["reconciliation"]["settlement"]["why"]


@pytest.mark.asyncio
async def test_two_values_disagree_is_ambiguous(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    rows = _rows(s, 602.28)
    extra = [dict(r, id=r["id"] + "-2", net_amount="0",
                  description=r["description"].replace("602.28", "602.27"))
             for r in rows if r["activity_type"] == "OPCSH"]
    t, _ = await _pass(monkeypatch, s, rows + extra, clock, feed, alp)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "ambiguous" and "disagree" in st["why"]


@pytest.mark.asyncio
async def test_cash_two_cents_off_is_ambiguous(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    q = sum(int(f["qty"]) for f in s["fills"] if f["kind"] == "settle"
            and f["role"] == "short_call")
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28, cash_for=-2.28 * 100 * q - 0.02),
                       clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "ambiguous"


@pytest.mark.asyncio
async def test_ambiguous_alerts_once_and_is_not_revisited(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    alerts, calls = [], []
    rows = _rows(s, 602.28, cash_for=1.0)
    await _pass(monkeypatch, s, rows, clock, feed, alp, alerts=alerts, calls=calls)
    await _pass(monkeypatch, s, rows, clock, feed, alp, alerts=alerts, calls=calls)
    assert len([k for k, _ in alerts if k.endswith("_settlement")]) == 1
    assert len(calls) == 1                                     # a terminal day isn't read again


@pytest.mark.asyncio
async def test_the_trueup_only_reads_the_broker(monkeypatch):
    """Pins GET-only: during the pass, any executor call that could send, replace or
    cancel an order fails the test."""
    s, clock, feed, alp = await _settled_itm_day()
    _activities(monkeypatch, _rows(s, 602.28))
    clock.t = at(NEXT, 8, 0)
    r = _runner(clock, feed, alp, PA)
    touched = []
    for name in ("place", "finish", "cancel_all", "cancel_working_for", "place_stop",
                 "combo", "submit"):
        if hasattr(r.ex, name):
            async def forbid(*a, _n=name, **k):
                touched.append(_n)
                raise AssertionError(f"true-up called ex.{_n}")
            setattr(r.ex, name, forbid)
    n_bodies = len(alp.bodies)
    await r._true_up_settlements(NEXT)
    t = await store.get_session(KEY, D)
    assert touched == [] and len(alp.bodies) == n_bodies
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


@pytest.mark.asyncio
async def test_two_itm_legs_wait_for_both_cash_rows(monkeypatch):
    """XSP runs through the call wing with no stops: short 600C and long 610C both
    settle in the money. Only the short's OPCSH has posted (the long's OPEXC is there,
    its cash not yet): stays provisional; with both posted it adjusts."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 611.0))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, replace(PA, stop_mult=100.0)).run_session(D)
    roles = {f["role"] for f in s["fills"] if f["kind"] == "settle"}
    assert {"short_call", "long_call"} <= roles
    lc_sym = occ_unpadded(occ(_leg(s, "long_call")))
    rows = _rows(s, 610.98)
    partial = [r for r in rows if not (r["activity_type"] == "OPCSH" and r["symbol"] == lc_sym)]
    t, _ = await _pass(monkeypatch, s, partial, clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "provisional"
    t, _ = await _pass(monkeypatch, s, rows, clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


@pytest.mark.asyncio
async def test_an_adjusted_day_is_never_read_again(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    calls = []
    rows = _rows(s, 602.28)
    await _pass(monkeypatch, s, rows, clock, feed, alp, calls=calls)
    await _pass(monkeypatch, s, rows, clock, feed, alp, calls=calls)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_settle_fill_and_trade_record_are_repriced(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp)
    fill = next(f for f in t["fills"] if f["kind"] == "settle" and f["role"] == "short_call")
    assert fill["price"] == pytest.approx(2.28)
    sc = _leg(t, "short_call")
    async with session_scope() as db:
        tr = await db.get(TradeRecord, sc["trade_id"])
    assert tr.exit_price == pytest.approx(sc["exit_price"])
    cost = tr.entry_price * tr.quantity * 100
    assert tr.return_pct == pytest.approx(round(sc["pnl"] / cost, 6))


@pytest.mark.asyncio
async def test_a_trade_record_that_is_not_closed_is_left_and_noted(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    sc = _leg(s, "short_call")
    async with session_scope() as db:
        tr = await db.get(TradeRecord, sc["trade_id"])
        tr.status, old = "open", tr.pnl
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp)
    async with session_scope() as db:
        assert (await db.get(TradeRecord, sc["trade_id"])).pnl == old
    assert t["reconciliation"]["settlement"]["trade_records_not_closed"] == [sc["trade_id"]]


@pytest.mark.asyncio
async def test_a_partial_close_and_split_settle_fills_reweight_the_exit(monkeypatch):
    """The short call had 1 contract bought back earlier at 1.50; the rest settled in two
    fills. Its exit is re-weighted over all its exits, only the settled part moves."""
    s, clock, feed, alp = await _settled_itm_day(equity=20_000)
    sc = _leg(s, "short_call")
    fill = next(f for f in s["fills"] if f["kind"] == "settle" and f["role"] == "short_call")
    q = int(fill["qty"])
    assert q >= 3
    fill["qty"] = q - 2
    s["fills"].append(dict(fill, qty=1))
    s["fills"].append(dict(fill, qty=1, kind="stop", price=1.50))
    sc["exit_price"] = (1.50 * 1 + 2.30 * (q - 1)) / q
    sc["exit_qty"] = q
    await store.save(s)
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp)
    assert _leg(t, "short_call")["exit_price"] == pytest.approx((1.50 + 2.28 * (q - 1)) / q)
    assert [f["price"] for f in t["fills"] if f["kind"] == "settle"
            and f["role"] == "short_call"] == [pytest.approx(2.28)] * 2


@pytest.mark.asyncio
async def test_a_put_settling_in_the_money(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 597.7))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PA).run_session(D)
    sp = _leg(s, "short_put")
    q = sum(int(f["qty"]) for f in s["fills"] if f["kind"] == "settle"
            and f["role"] == "short_put")
    t, _ = await _pass(monkeypatch, s, _rows(s, 597.72), clock, feed, alp)
    assert _leg(t, "short_put")["pnl"] == pytest.approx(sp["pnl"] + 0.02 * 100 * q)
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


@pytest.mark.asyncio
async def test_a_sim_day_is_never_trued_up(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    s["mode"] = "sim"
    await store.save(s)
    calls = []
    await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp, calls=calls)
    assert calls == []


@pytest.mark.asyncio
async def test_since_is_a_lower_bound(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    rec = dict(s["reconciliation"])
    rec.pop("settlement")
    s["reconciliation"] = rec
    await store.save(s)
    calls = []
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp,
                       params=replace(PA, settlement_trueup_since=NEXT), calls=calls)
    assert calls == [] and "settlement" not in t["reconciliation"]


def test_an_invalid_since_setting_disables_backfill_not_startup():
    from app.config import Settings
    from app.strategies.iron_fly.params import IronFlyParams
    p = IronFlyParams.for_xsp(Settings(xsp_fly_settlement_trueup_since="17-12-2026"))
    assert p.settlement_trueup_since is None


@pytest.mark.asyncio
async def test_still_missing_after_two_days_alerts_once(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    alerts = []
    later = D.replace(day=D.day + 3)
    await _pass(monkeypatch, s, [], clock, feed, alp, today=later, alerts=alerts)
    await _pass(monkeypatch, s, [], clock, feed, alp, today=later, alerts=alerts)
    t = await store.get_session(KEY, D)
    assert t["reconciliation"]["settlement"]["status"] == "provisional"
    assert len([k for k, _ in alerts if k.endswith("_settlement")]) == 1


@pytest.mark.asyncio
async def test_a_failed_read_alerts_once_a_day_and_retries(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    from app.broker import activities

    async def boom(*a, **k):
        raise ConnectionError("alpaca down")
    monkeypatch.setattr(activities, "account_activities", boom)
    alerts = []
    clock.t = at(NEXT, 8, 0)
    r = _runner(clock, feed, alp, PA, alerts=alerts)
    await r.recover_stale(NEXT)
    await r.recover_stale(NEXT)
    assert len([k for k, _ in alerts if k.endswith("_settlement")]) == 1
    assert (await store.get_session(KEY, D))["reconciliation"]["settlement"]["status"] \
        == "provisional"


@pytest.mark.asyncio
async def test_a_rerun_of_complete_keeps_the_trued_up_status(monkeypatch):
    s, clock, feed, alp = await _settled_itm_day()
    t, r = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp)
    await r._complete(t, t["settlement_price"])
    assert (await store.get_session(KEY, D))["reconciliation"]["settlement"]["status"] \
        == "adjusted"


# --- CODE REVIEWER #165 round 2 (tests only) -------------------------------------------
@pytest.mark.asyncio
async def test_cash_on_an_out_of_the_money_leg_is_ambiguous(monkeypatch):
    """N06: an OPCSH on the short put, which is out of the money at Alpaca's value."""
    s, clock, feed, alp = await _settled_itm_day()
    sp_sym = occ_unpadded(occ(_leg(s, "short_put")))
    rows = _rows(s, 602.28)
    rows.append({"id": "x::sp:c", "activity_type": "OPCSH", "date": D.isoformat(),
                 "net_amount": "-5", "symbol": sp_sym, "status": "executed",
                 "description": "exercise ((XSP_px=602.28)-(strike=600))*(mult=100)*(qty=1)"})
    t, _ = await _pass(monkeypatch, s, rows, clock, feed, alp)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "ambiguous" and "out of the money" in st["why"]


@pytest.mark.asyncio
async def test_opexp_on_an_in_the_money_leg_is_ambiguous(monkeypatch):
    """N07: Alpaca's value comes from the short call's OPCSH; the long 610 call is in the
    money at it (611 run, stops off) but posted only as expired."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 611.0))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, replace(PA, stop_mult=100.0)).run_session(D)
    lc = _leg(s, "long_call")
    lc_sym = occ_unpadded(occ(lc))
    rows = [r for r in _rows(s, 610.98) if r["symbol"] != lc_sym]
    rows.append({"id": "x::lc:x", "activity_type": "OPEXP", "date": D.isoformat(),
                 "net_amount": "0", "symbol": lc_sym, "qty": "-1", "status": "executed"})
    t, _ = await _pass(monkeypatch, s, rows, clock, feed, alp)
    st = t["reconciliation"]["settlement"]
    assert st["status"] == "ambiguous" and "expired at Alpaca but is in the money" in st["why"]


@pytest.mark.asyncio
async def test_cash_one_cent_off_is_ambiguous(monkeypatch):
    """N04: the tolerance is half a cent: one cent off is not accepted."""
    s, clock, feed, alp = await _settled_itm_day()
    q = sum(int(f["qty"]) for f in s["fills"] if f["kind"] == "settle"
            and f["role"] == "short_call")
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28, cash_for=-2.28 * 100 * q - 0.01),
                       clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "ambiguous"


@pytest.mark.asyncio
async def test_the_backfill_scans_30_days_or_back_to_since(monkeypatch):
    """N19-N21: a provisional day 40 days old is outside the default 30-day scan, and
    inside it once SINCE reaches back to it."""
    from datetime import timedelta
    s, clock, feed, alp = await _settled_itm_day()
    later = D + timedelta(days=40)
    calls = []
    await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp, today=later, calls=calls)
    assert calls == []
    await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp, today=later, calls=calls,
                params=replace(PA, settlement_trueup_since=D))
    assert len(calls) == 1
    assert (await store.get_session(KEY, D))["reconciliation"]["settlement"]["status"] \
        == "adjusted"


@pytest.mark.asyncio
async def test_a_day_29_days_old_is_inside_the_default_scan(monkeypatch):
    from datetime import timedelta
    s, clock, feed, alp = await _settled_itm_day()
    calls = []
    await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp,
                today=D + timedelta(days=29), calls=calls)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_waiting_alert_starts_two_days_after_the_session(monkeypatch):
    """N15/N16: nothing posted one day on -> no alert; two days on -> one alert."""
    from datetime import timedelta
    s, clock, feed, alp = await _settled_itm_day()
    alerts = []
    await _pass(monkeypatch, s, [], clock, feed, alp, today=D + timedelta(days=1),
                alerts=alerts)
    assert not [k for k, _ in alerts if k.endswith("_settlement")]
    await _pass(monkeypatch, s, [], clock, feed, alp, today=D + timedelta(days=2),
                alerts=alerts)
    assert len([k for k, _ in alerts if k.endswith("_settlement")]) == 1


@pytest.mark.asyncio
async def test_rows_alpaca_returns_only_for_a_later_query_day_are_found(monkeypatch):
    """M03: over a weekend Alpaca can return a session's rows only for a query date
    three days later (modelled as _eff=3): the read window must reach d+4."""
    s, clock, feed, alp = await _settled_itm_day()
    rows = [dict(r, _eff=3) for r in _rows(s, 602.28)]
    t, _ = await _pass(monkeypatch, s, rows, clock, feed, alp)
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


@pytest.mark.asyncio
async def test_the_waiting_alert_counts_trading_days_not_calendar_days(monkeypatch):
    """A Wednesday-before-Thanksgiving session (2026-11-25): Thu is a holiday, Fri a
    half day, then the weekend. Sunday is 4 calendar days on but only 1 trading day:
    no alert; Monday is the 2nd trading day: one alert."""
    from datetime import date as _date
    day = _date(2026, 11, 25)
    clock = SimClock(at(day, 9, 0))
    feed = FakeFeed(clock, ramp(at(day, 15, 50), at(day, 16, 0), 600.0, 602.3))
    alp = FakeAlpaca(feed)
    s = await _runner(clock, feed, alp, PA).run_session(day)
    assert s["reconciliation"]["settlement"]["status"] == "provisional"
    alerts = []
    _activities(monkeypatch, [])
    for today in (_date(2026, 11, 29), _date(2026, 11, 30)):
        clock.t = at(today, 8, 0)
        await _runner(clock, feed, alp, PA, alerts=alerts).recover_stale(today)
        if today.day == 29:
            assert not [k for k, _ in alerts if k.endswith("_settlement")]
    assert len([k for k, _ in alerts if k.endswith("_settlement")]) == 1


def test_the_worker_start_params_are_json_safe_with_a_since_date():
    """2026-12-19 (207ec90 restart): the worker-start journal event failed to save
    ("Object of type date is not JSON serializable") once XSP_FLY_SETTLEMENT_TRUEUP_SINCE
    was set. Every param must serialize."""
    import json
    from datetime import date as _date
    from app.strategies.iron_fly.params import IronFlyParams
    from app.strategies.iron_fly.runner import _params_dict
    p = replace(IronFlyParams.for_xsp(), settlement_trueup_since=_date(2026, 12, 17))
    d = json.loads(json.dumps(_params_dict(p)))
    assert d["settlement_trueup_since"] == "2026-12-17"
    assert d["entry_time"] == "09:45" and d["entry_fill_cutoff"] == "15:00"


@pytest.mark.asyncio
async def test_a_recent_since_still_scans_the_last_30_days(monkeypatch):
    """CODE REVIEWER #165 nit (N19): with SINCE = yesterday, a provisional day 10 days
    back is still trued up (the scan starts at min(SINCE, today - 30d))."""
    from datetime import timedelta
    s, clock, feed, alp = await _settled_itm_day()
    today = D + timedelta(days=10)
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp, today=today,
                       params=replace(PA, settlement_trueup_since=today - timedelta(days=1)))
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


# --- the account stamp (PM / BACKEND, 2026-12-23) ---------------------------------------
@pytest.mark.asyncio
async def test_sessions_are_stamped_with_the_account_mode_and_keep_it(monkeypatch):
    """mode stays the executor kind ("alpaca_paper"); reconciliation["account"] records
    the Alpaca account it ran on ("paper" | "live", app.broker.account_mode.mode()) and
    survives the close-out and the settlement true-up."""
    from app.broker import account_mode
    monkeypatch.setattr(account_mode, "mode", lambda: "live")
    s, clock, feed, alp = await _settled_itm_day()
    assert s["mode"] == "alpaca_paper"
    assert s["reconciliation"]["account"] == "live"
    t, _ = await _pass(monkeypatch, s, _rows(s, 602.28), clock, feed, alp)
    assert t["reconciliation"]["account"] == "live"
    assert t["reconciliation"]["settlement"]["status"] == "adjusted"


@pytest.mark.asyncio
async def test_paper_is_stamped_paper_and_a_skipped_day_is_stamped_too(monkeypatch):
    from app.broker import account_mode
    monkeypatch.setattr(account_mode, "mode", lambda: "paper")
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 600.0),
                    has_expiry=False)                    # no 0DTE listed: skipped
    alp = FakeAlpaca(feed)
    s = await _runner(clock, feed, alp, PA).run_session(D)
    assert s["status"] == "skipped"
    assert (await store.get_session(KEY, D))["reconciliation"]["account"] == "paper"
