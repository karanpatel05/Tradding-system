"""Fees for display (Positions and Performance): gross - fees == the existing net to
the cent everywhere; fees are the figure behind each net (the estimate, Alpaca's
actual once booked); unknown is None."""
from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from app.services import fee_display as fd
from app.services import fee_reconciler as fr
from app.services import strategy_summary as ss


def test_a_qqq_loss_reconciles():
    # made-up: credit 0.40, debit 0.65, 1 spread: net -25.16 with 4 fills x $0.04 estimated
    assert fd.gross(-25.16, fd.cents(0.16)) == -25.0
    assert round(fd.gross(-25.16, 0.16) - 0.16, 2) == -25.16
    assert fd.gross(None, 0.16) is None and fd.gross(-25.16, None) is None


def test_session_estimates_come_from_each_store():
    assert fd.session_estimate({"fees": 0.48}) == 0.48                 # the iron fly column
    assert fd.session_estimate({"realized_pnl": -25.16, "data": {"fees": 0.16}}) == 0.16
    assert fd.session_estimate({"realized_pnl": 1.0, "data": {}}) == 0.0   # as booked_fees
    assert fd.session_estimate({"realized_pnl": 1.0}) is None               # no fee field
    assert fd.session_estimate({"fees": "estimated"}) is None           # never a status string


def _cal():
    rows = [
        {"session_date": "2026-12-07", "status": "settled", "realized_pnl": 100.0,
         "fees": 0.5},
        {"session_date": "2026-12-08", "status": "settled", "realized_pnl": -25.16,
         "data": {"fees": 0.16}},
        {"session_date": "2026-12-09", "status": "skipped", "realized_pnl": None},
    ]
    ups = {("x", "2026-12-07"): {"estimated": 0.5, "actual": 0.42, "status": "complete"}}
    return fr.apply_to_days("x", ss.daily_from_sessions(rows), ups)


def test_pnl_days_months_year_reconcile_to_the_cent():
    days = _cal()
    d7, d8 = days["2026-12-07"], days["2026-12-08"]
    assert (d7["pnl"], d7["fees"], d7["fees_status"], d7["gross"]) == (100.08, 0.42, "actual", 100.5)
    assert (d8["pnl"], d8["fees"], d8["fees_status"], d8["gross"]) == (-25.16, 0.16, "estimated", -25.0)
    c = ss.pnl_calendar(days, 2026, date(2026, 12, 10))
    dec = c["months"][11]
    assert dec["fees"] == 0.58 and dec["fees_status"] == "estimated"
    assert dec["gross"] == round(dec["pnl"] + dec["fees"], 2) == 75.5
    assert c["total_fees"] == 0.58 and c["total_gross"] == round(c["total"] + 0.58, 2)
    assert c["fees_status"] == "estimated"
    assert c["month_to_date_fees"] == 0.58 and c["year_to_date_fees"] == 0.58
    assert c["month_to_date_gross"] == round(c["month_to_date"] + 0.58, 2)
    assert c["year_to_date_gross"] == round(c["year_to_date"] + 0.58, 2)
    for r in [d7, d8, dec]:
        assert round(r["gross"] - r["fees"], 2) == r["pnl"]
    assert round(c["total_gross"] - c["total_fees"], 2) == c["total"]


def test_a_period_with_an_unknown_fee_has_null_fees():
    days = fr.apply_to_days("x", ss.daily_from_trades([
        SimpleNamespace(id=1, strategy_key="x", entry_time=None, transmitted=False,
                        status="closed", pnl=10.0, exit_time=__import__("datetime").datetime(
            2026, 12, 7, 18, tzinfo=__import__("datetime").timezone.utc))]), {})
    c = ss.pnl_calendar(days, 2026, date(2026, 12, 10))
    assert c["total_fees"] is None and c["total_gross"] is None
    assert c["months"][11]["fees"] is None and c["year_to_date_fees"] is None


def test_an_all_booked_month_is_actual():
    rows = [{"session_date": "2026-11-03", "status": "settled", "realized_pnl": 10.0,
             "fees": 0.2}]
    ups = {("x", "2026-11-03"): {"estimated": 0.2, "actual": 0.2, "status": "complete"}}
    c = ss.pnl_calendar(fr.apply_to_days("x", ss.daily_from_sessions(rows), ups), 2026,
                        date(2026, 12, 10))
    assert c["months"][10]["fees_status"] == "actual"


def test_fees_to_close_follows_the_strategys_own_rule():
    opt = [{"symbol": "QQQ261228P00520000", "quantity": 2}]
    hold = SimpleNamespace(params=SimpleNamespace(hold_to_expiry=True, fees_per_contract=0.04))
    settle = SimpleNamespace(params=SimpleNamespace(close_before_settlement=False))
    close = SimpleNamespace(params=SimpleNamespace(hold_to_expiry=False, fees_per_contract=0.04))
    assert fd.fees_to_close(hold, opt) == 0.0
    assert fd.fees_to_close(settle, opt) == 0.0
    assert fd.fees_to_close(close, opt) == 0.08
    assert fd.fees_to_close(close, []) == 0.0
    assert fd.fees_to_close(close, None) is None
    assert fd.fees_to_close(close, [{"symbol": "QQQ", "quantity": 100}]) is None


def test_session_rows_get_the_estimate_and_the_actual_once_booked(monkeypatch):
    async def booked(day):
        return {"2026-12-07": 0.5, "2026-12-08": 0.16}[day.isoformat()]

    async def ups(key=None):
        return {("x", "2026-12-07"): {"estimated": 0.5, "actual": 0.42, "status": "complete"}}
    monkeypatch.setattr(fr, "trueups", ups)
    strat = SimpleNamespace(key="x", booked_fees=booked)
    view = {"sessions": [{"session_date": "2026-12-07", "realized_pnl": 100.0},
                         {"session_date": "2026-12-08", "realized_pnl": -25.16}]}
    rows = asyncio.run(fd.add_session_fees(strat, view))["sessions"]
    assert rows[0] == {"session_date": "2026-12-07", "realized_pnl": 100.0, "fees": 0.5,
                       "fees_status": "estimated", "gross_pnl": 100.5,
                       "fees_actual": 0.42, "realized_pnl_actual": 100.08}
    assert rows[1]["gross_pnl"] == -25.0 and "fees_actual" not in rows[1]


def test_live_positions_get_todays_fees(monkeypatch):
    async def booked(day):
        return 0.16
    strat = SimpleNamespace(key="x", booked_fees=booked,
                            params=SimpleNamespace(hold_to_expiry=True))
    out = asyncio.run(fd.add_live_fees(strat, {"positions": [], "realized_pnl": -25.16},
                                       date(2026, 12, 24)))
    assert out["fees"] == 0.16 and out["fees_status"] == "estimated"
    assert out["gross_realized"] == -25.0 and out["fees_to_close_est"] == 0.0


# --- CODE REVIEWER #231 blockers ---

def test_an_open_qqq_spread_shows_no_fees_until_they_are_in_the_net():
    """QQQ books data.fees at each fill but into the net only when realized_pnl is set:
    an open spread's fees are 0.0 inside its net, so the gross is never a fake profit."""
    open_row = {"session_date": "2026-12-24", "status": "open", "realized_pnl": None,
                "data": {"fees": 0.16}}
    closed = {"session_date": "2026-12-22", "status": "closed", "realized_pnl": 50.0,
              "data": {"fees": 0.16}}
    assert fd.session_estimate(open_row) == 0.0
    assert fd.session_estimate(closed) == 0.16
    days = fr.apply_to_days("qqq_credit_spread", ss.daily_from_sessions([closed, open_row]), {})
    c = ss.pnl_calendar(days, 2026, date(2026, 12, 24), today_pnl=0.0)
    assert (c["today"], c["today_fees"], c["today_gross"]) == (0.0, 0.0, 0.0)
    assert (c["month_to_date"], c["month_to_date_fees"], c["month_to_date_gross"]) == \
        (50.0, 0.16, 50.16)


def test_a_qqq_row_without_a_fee_figure_counts_as_zero():
    """A skipped day, today's pending row or a row from before ADR-0012 has no data.fees:
    0.0 (as QQQ's booked_fees), never None for every period."""
    rows = [{"session_date": "2026-12-22", "status": "closed", "realized_pnl": 50.0,
             "data": {"fees": 0.16}},
            {"session_date": "2026-12-23", "status": "skipped", "realized_pnl": None,
             "data": {}},
            {"session_date": "2026-12-21", "status": "closed", "realized_pnl": 10.0,
             "data": {}}]
    assert fd.session_estimate(rows[2]) == 0.0
    days = fr.apply_to_days("qqq_credit_spread", ss.daily_from_sessions(rows), {})
    c = ss.pnl_calendar(days, 2026, date(2026, 12, 23), today_pnl=0.0)
    assert c["total_fees"] == 0.16 and c["total_gross"] == 60.16
    assert c["month_to_date_fees"] == 0.16 and c["year_to_date_fees"] == 0.16
    assert c["today_fees"] == 0.0 and c["months"][11]["fees"] == 0.16
    assert days["2026-12-23"]["fees_status"] == "estimated" and days["2026-12-23"]["gross"] is None


def test_live_qqq_fees_are_zero_while_the_spread_is_open():
    async def booked(day):
        return 0.16

    async def open_session(day):
        return {"status": "open", "realized_pnl": None}

    async def closed_session(day):
        return {"status": "closed", "realized_pnl": -25.16}
    strat = SimpleNamespace(key="qqq_credit_spread", booked_fees=booked,
                            session_today=open_session,
                            params=SimpleNamespace(hold_to_expiry=True))
    out = asyncio.run(fd.add_live_fees(strat, {"positions": [], "realized_pnl": 0.0},
                                       date(2026, 12, 24)))
    assert out["fees"] == 0.0 and out["gross_realized"] == 0.0
    strat.session_today = closed_session
    out = asyncio.run(fd.add_live_fees(strat, {"positions": [], "realized_pnl": -25.16},
                                       date(2026, 12, 24)))
    assert out["fees"] == 0.16 and out["gross_realized"] == -25.0


def test_an_empty_period_is_zero_and_estimated():
    assert fd.rollup([]) == {"fees": 0.0, "fees_status": "estimated"}


def test_an_open_qqq_sessions_row_shows_no_fees_beside_a_missing_net(monkeypatch):
    """CODE REVIEWER #231 nit: the /sessions open-QQQ branch. data.fees is booked at the
    fill, but none of it is in the net yet, so the row shows 0.0 and never queries."""
    queried = []

    async def booked(day):
        queried.append(day)
        return 0.16

    async def ups(key=None):
        return {}
    monkeypatch.setattr(fr, "trueups", ups)
    strat = SimpleNamespace(key="qqq_credit_spread", booked_fees=booked)
    view = {"sessions": [{"session_date": "2026-12-24", "realized_pnl": None}]}
    row = asyncio.run(fd.add_session_fees(strat, view))["sessions"][0]
    assert row["fees"] == 0.0 and row["gross_pnl"] is None and queried == []


def test_an_empty_period_is_the_float_zero():
    fees = fd.rollup([])["fees"]
    assert fees == 0.0 and isinstance(fees, float)
