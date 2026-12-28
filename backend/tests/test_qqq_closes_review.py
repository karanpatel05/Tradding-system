"""Closes at Alpaca: what the review of 2026-12-28 found, each as a whole made-up day (part H)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.broker import ledger
from app.db import base
from app.db.models import TradeRecord
from app.services import fee_actuals
from app.strategies.qqq_credit_spread import hand_closes, store
from tests.qqq_alpaca_day import DAY, KEY, LONG, SHORT, open_day
from tests.test_qqq_closed_at_alpaca import (BUY, SELL, _fresh, by_hand, go_to, settled)  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
BUY_BACK = "Buy it back at Alpaca"


def alpaca_closes_only_the_short(day):
    day.alpaca.liquidate(0.50, 0.20)
    order, = [o for o in day.alpaca.orders.values() if o.get("origin") == "broker"]
    order["legs"] = [leg for leg in order["legs"] if leg["symbol"] == SHORT]


# --- the alert about an unprotected short -------------------------------------------------------------
async def test_no_order_to_buy_back_a_short_that_alpaca_already_closed(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 46)
    alpaca_closes_only_the_short(day)
    day.clock.t += timedelta(seconds=30)
    by_hand(day, SELL)
    assert not any(day.alpaca._net().values())
    await day.expiry_pass()
    await day.until(16, 10)
    assert any(hand_closes.NOT_BOOKED in a for a in day.alerts)
    assert not [a for a in day.alerts if BUY_BACK in a or "PROTECT" in a.upper()], day.alerts


async def test_no_order_to_buy_back_while_the_spread_is_whole(monkeypatch, tmp_path):
    """The user bought and sold one more of the long contract for themselves."""
    day = await open_day(monkeypatch, tmp_path)
    day.clock.t -= timedelta(minutes=5)
    by_hand(day, (LONG, "buy", 0.40))
    day.clock.t += timedelta(minutes=5)
    await day.until(14, 0)
    by_hand(day, SELL)
    await day.expiry_pass()
    await day.until(16, 10)
    assert not [a for a in day.alerts if BUY_BACK in a or "PROTECT" in a.upper()], day.alerts


@pytest.mark.parametrize("readable", [True, False])
async def test_a_short_without_its_long_is_told_at_once(monkeypatch, tmp_path, readable):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    by_hand(day, SELL)
    real, reads = hand_closes._account, []

    async def account(short, long):
        reads.append(1)
        if not readable and len(reads) == 2:               # the first one belongs to ``look``
            raise ValueError("down")
        return await real(short, long)
    monkeypatch.setattr(hand_closes, "_account", account)
    await day.expiry_pass()
    told = [a for a in day.alerts if hand_closes.NOT_BOOKED in a]
    assert len(told) == 1 and (BUY_BACK in told[0]) == readable
    assert readable or "Check at once" in told[0]
    await day.expiry_pass()                                # now it can be read, and it is really bare
    assert len([a for a in day.alerts if BUY_BACK in a]) == 1


async def test_a_bare_short_is_told_also_when_the_orders_cannot_say_it(monkeypatch, tmp_path):
    """The long went by a replaced order: no fill counts for sure, but the account shows it."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    oid, = by_hand(day, SELL)
    day.alpaca.orders[oid]["status"] = "replaced"
    await day.expiry_pass()
    assert len([a for a in day.alerts if BUY_BACK in a]) == 1, day.alerts


# --- the user's own trades before the entry, and unknown states -----------------------------------------
@pytest.mark.parametrize("status", ["filled", "replaced"])
async def test_the_users_round_trip_before_the_entry_changes_nothing(monkeypatch, tmp_path, status):
    day = await open_day(monkeypatch, tmp_path)
    day.clock.t -= timedelta(minutes=5)
    oid, = by_hand(day, (LONG, "buy", 0.40))
    by_hand(day, SELL)
    day.alpaca.orders[oid]["status"] = status
    day.clock.t += timedelta(minutes=5)
    await day.until(16, 10)
    sess = await day.session()
    assert sess["status"] == "expiry_pending" and sess["realized_pnl"] is not None, sess["reason"]


async def test_a_close_that_alpaca_still_calculates_is_never_held_to_expiry(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 59)
    ids = by_hand(day, BUY, SELL)
    for oid in ids:
        day.alpaca.orders[oid]["status"] = "calculated"
    await day.expiry_pass()
    go_to(day, 16, 5)
    assert await day.runner.classify_once(DAY) == "retry"
    sess = await day.session()
    assert sess["status"] == "open" and sess["realized_pnl"] is None
    for oid in ids:
        day.alpaca.orders[oid]["status"] = "filled"
    await day.runner.classify_once(DAY)
    await settled(day)


# --- money ----------------------------------------------------------------------------------------------
async def test_the_closing_orders_fees_belong_to_the_days_strategy(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    mine = by_hand(day, BUY, SELL)
    before = await fee_actuals.load_fill_owners()
    assert not set(mine) & set(before.orders)
    await day.expiry_pass()
    await settled(day)
    other, = by_hand(day, ("QQQ991231P00300000", "buy", 0.10))
    owners = await fee_actuals.load_fill_owners()
    assert {owners.orders.get(oid) for oid in mine} == {KEY} and other not in owners.orders


async def test_three_spreads_are_booked_to_the_cent(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, qty=3)
    await day.until(14, 0)
    by_hand(day, (SHORT, "buy", 0.50))
    by_hand(day, (SHORT, "buy", 0.51), qty=2)
    by_hand(day, SELL, qty=3)
    await day.expiry_pass()
    sess = await day.session()
    assert sess["status"] == "settled"
    want = round(sess["data"]["filled_credit"] * 300 - 152 + 60 - sess["data"]["fees"], 2)
    assert sess["realized_pnl"] == pytest.approx(want)
    async with base.session_scope() as s:
        rows = (await s.execute(select(TradeRecord))).scalars().all()
    assert round(sum(t.pnl for t in rows), 2) == sess["realized_pnl"]


@pytest.mark.parametrize("refused_first", [False, True])
async def test_a_result_booked_before_is_kept(monkeypatch, tmp_path, refused_first):
    """The app had closed a part itself and booked it; the user closes the rest."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    sess = await day.session()
    async with base.session_scope() as s:
        row = await s.get(store.QqqSpreadSession, sess["id"])
        row.realized_pnl = -2.0
    if refused_first:
        assert await store.mark_hand_close(await day.session(), f"{hand_closes.NOT_BOOKED}: a test", {})
        assert (await day.session())["realized_pnl"] is None
    sess = await day.session()
    closes = {"short": 0.50, "long": 0.20, "qty": 1, "orders": [], "at": day.clock.now()}
    row = await store.book_hand_close(sess, closes, day.clock.now())
    async with base.session_scope() as s:
        legs = round(sum(t.pnl for t in (await s.execute(select(TradeRecord))).scalars()), 2)
    assert row["realized_pnl"] == pytest.approx(legs - 2.0)


# --- booked by hand ---------------------------------------------------------------------------------------
async def test_a_day_booked_by_hand_is_no_longer_shown_as_not_booked(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    by_hand(day, BUY)
    await day.until(16, 10)
    assert DAY in await hand_closes.unbooked(KEY)
    sess = await day.session()
    async with base.session_scope() as s:
        row = await s.get(store.QqqSpreadSession, sess["id"])
        row.status, row.reason, row.realized_pnl = "settled", "booked by hand", -17.1
    ledger.reset_history_cache()
    await day.expiry_pass()
    sess = await day.session()
    assert await hand_closes.unbooked(KEY) == {}
    assert hand_closes.shown(KEY, DAY, sess["status"], sess["reason"], sess["data"]) == {}
