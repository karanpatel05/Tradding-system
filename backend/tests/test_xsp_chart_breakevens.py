"""XSP chart overlay hook (ADR-0028): chart_breakevens(session) returns the fly's two
breakevens, body -/+ net credit per share, on the XSP scale; nothing when there's no
opened fly."""
from __future__ import annotations

import pytest

from app.strategies.iron_fly.strategy import XspIronFlyStrategy

S = XspIronFlyStrategy()


def test_an_open_or_settled_fly_has_two_breakevens():
    sess = {"status": "open", "body_strike": 701.0, "net_credit": 4.37}
    assert S.chart_breakevens(sess) == [pytest.approx(696.63), pytest.approx(705.37)]
    assert S.chart_breakevens(dict(sess, status="settled")) == S.chart_breakevens(sess)


@pytest.mark.parametrize("sess", [
    None,                                                      # no session (cap 0)
    {"status": "waiting", "body_strike": None, "net_credit": None},
    {"status": "skipped"},
    {"status": "entering", "body_strike": 701.0, "net_credit": None},   # nothing filled
    {"status": "open", "body_strike": 701.0, "net_credit": 0.0},
])
def test_no_opened_fly_no_breakevens(sess):
    assert S.chart_breakevens(sess) == []


def test_the_overlay_is_on_the_xsp_scale_not_spx():
    """The user chose no SPX overlay and no x10 mapping: values are XSP strikes."""
    b = S.chart_breakevens({"body_strike": 690.0, "net_credit": 4.0})
    assert b == [686.0, 694.0] and all(600 < x < 800 for x in b)


# --- chart_session / chart_overlay (#221 hooks) -----------------------------------------
from datetime import date

import pytest_asyncio

from app.strategies.iron_fly import store

KEY, DAY = "xsp_iron_fly", date(2026, 12, 21)


@pytest_asyncio.fixture
async def db():
    from sqlalchemy import delete
    from app.db.base import init_db, session_scope
    from app.db.models import IronFlySession
    await init_db()
    async with session_scope() as s:
        await s.execute(delete(IronFlySession).where(IronFlySession.strategy_key == KEY))
    yield


def _legs(qty=12, exit_short_call=0, exit_all=False):
    out = []
    for role, k in (("short_call", 701), ("short_put", 701), ("long_call", 711),
                    ("long_put", 691)):
        x = qty if exit_all else (exit_short_call if role == "short_call" else 0)
        out.append({"role": role, "strike": float(k), "qty": qty, "exit_qty": x,
                    "right": role.split("_")[1][0].upper(), "action": "SELL"
                    if role.startswith("short") else "BUY"})
    return out


async def _row(**kw):
    return await store.create_session(KEY, DAY, mode="alpaca_paper", ticker="XSP", **kw)


@pytest.mark.asyncio
async def test_no_session_is_no_position(db):
    assert await S.chart_session(DAY) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["waiting", "skipped", "missed", "failed"])
async def test_no_fill_rows_are_no_position(db, status):
    await _row(status=status, reason="x")
    assert await S.chart_session(DAY) is None


@pytest.mark.asyncio
async def test_entering_with_nothing_filled_is_no_position(db):
    await _row(status="entering", legs=_legs(qty=0), body_strike=701.0)
    assert await S.chart_session(DAY) is None


@pytest.mark.asyncio
async def test_an_open_fly_is_open_with_its_lines(db):
    await _row(status="open", legs=_legs(), body_strike=701.0, net_credit=4.37)
    cs = await S.chart_session(DAY)
    assert cs["state"] == "open" and cs["status"] == "open"
    lines = await S.chart_overlay(cs)
    assert [(l["kind"], l["price"]) for l in lines] == [
        ("body", 701.0), ("wing", 711.0), ("wing", 691.0),
        ("breakeven", pytest.approx(696.63)), ("breakeven", pytest.approx(705.37))]


@pytest.mark.asyncio
async def test_a_partly_filled_entry_is_open(db):
    await _row(status="entering", legs=_legs(qty=3), body_strike=701.0)
    assert (await S.chart_session(DAY))["state"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["settled", "closed", "killed"])
async def test_settled_or_closed_is_settled(db, status):
    await _row(status=status, legs=_legs(exit_all=True), body_strike=701.0, net_credit=4.37)
    cs = await S.chart_session(DAY)
    assert cs["state"] == "settled"
    assert [l["kind"] for l in await S.chart_overlay(cs)].count("breakeven") == 2


@pytest.mark.asyncio
async def test_an_error_row_follows_its_open_legs(db):
    await _row(status="error", legs=_legs(exit_short_call=12), body_strike=701.0)
    assert (await S.chart_session(DAY))["state"] == "open"
    await store.save(dict(await store.get_session(KEY, DAY), legs=_legs(exit_all=True)))
    assert (await S.chart_session(DAY))["state"] == "settled"


@pytest.mark.asyncio
async def test_after_the_close_until_settlement_books_it_is_expiring(db, monkeypatch):
    """ARCHITECT's final contract: open until the close; expiring from the close until
    the cash settlement books; then settled."""
    from datetime import datetime, timezone
    from app.strategies.iron_fly import strategy as st
    close = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)          # 16:00 ET
    await _row(status="open", legs=_legs(), body_strike=701.0, net_credit=4.37,
               close_time=close)
    monkeypatch.setattr(st, "_chart_now", lambda: datetime(2026, 12, 21, 20, 59, tzinfo=timezone.utc))
    assert (await S.chart_session(DAY))["state"] == "open"
    monkeypatch.setattr(st, "_chart_now", lambda: datetime(2026, 12, 21, 21, 0, 30, tzinfo=timezone.utc))
    cs = await S.chart_session(DAY)
    assert cs["state"] == "expiring" and cs["close_time"] == close
    assert [l["kind"] for l in await S.chart_overlay(cs)].count("breakeven") == 2
    await store.save(dict(await store.get_session(KEY, DAY), status="settled",
                          legs=_legs(exit_all=True)))
    assert (await S.chart_session(DAY))["state"] == "settled"
