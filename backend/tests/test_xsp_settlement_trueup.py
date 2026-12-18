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


async def _settled_itm_day():
    """A day whose short call settles in the money: XSP drifts to 602.30 into the bell
    (the app's 16:01 read), short call 600 -> intrinsic 2.30."""
    clock = SimClock(at(D, 9, 0))
    feed = FakeFeed(clock, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 602.3))
    alp = await _bound_fake(clock, feed)
    s = await _runner(clock, feed, alp, PA).run_session(D)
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
    from app.broker import activities

    async def fake(types=("FILL", "FEE"), *, on=None, after=None, until=None):
        if calls is not None:
            calls.append((types, after, until))
        return list(rows)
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
    assert st["status"] == "ambiguous" and "!= intrinsic" in st["why"]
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
    s = await _runner(clock, feed, alp, PA, equity=60_000).run_session(D)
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
