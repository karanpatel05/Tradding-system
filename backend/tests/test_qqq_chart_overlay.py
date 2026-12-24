"""ADR-0028: the QQQ spread's chart session (open / expiring / settled / no_position) and
its lines (short, long, breakeven). No P&L here - the router takes it from live_positions."""
from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.strategies.qqq_credit_spread import chart
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

FULL, HALF = date(2026, 12, 23), date(2026, 12, 24)


def _et(d, hh, mm, ss=0):
    return datetime.combine(d, time(hh, mm, ss), L.ET)


def _row(day=FULL, status="open", right="P", short=520.0, long_=519.0, credit=0.38,
         qty=1, **data):
    sig = {"right": right, "short_strike": short, "long_strike": long_}
    base = {"signal": sig, "entry_quantity": qty, "open_qty": qty,
            "entry_time": _et(day, 10, 30, 12).isoformat()}
    if credit is not None:
        base["filled_credit"] = credit
    return {"session_date": day.isoformat(), "status": status, "data": {**base, **data}}


def _lines(row, now=None):
    return chart.overlay_lines(chart.session_state(row, now or _et(FULL, 11, 0)))


# -------------------------------------------------------------------------------- lines
def test_a_put_spreads_lines_and_breakeven_below_the_short():
    assert _lines(_row()) == [
        {"price": 520.0, "kind": "short", "label": "Short 520 P"},
        {"price": 519.0, "kind": "long", "label": "Long 519 P"},
        {"price": 519.62, "kind": "breakeven", "label": "Breakeven 519.62"}]


def test_a_call_spreads_breakeven_above_the_short():
    lines = _lines(_row(right="C", short=675.0, long_=676.0, credit=0.46))
    assert [x["label"] for x in lines] == ["Short 675 C", "Long 676 C", "Breakeven 675.46"]
    assert lines[2]["price"] == 675.46


def test_half_strikes_keep_their_cents():
    lines = _lines(_row(short=520.5, long_=519.5, credit=0.4))
    assert lines[0]["label"] == "Short 520.50 P" and lines[2]["price"] == 520.1


def test_no_credit_yet_draws_the_strikes_only():
    assert [x["kind"] for x in _lines(_row(credit=None))] == ["short", "long"]


def test_a_share_lot_day_draws_no_option_lines():
    assert _lines(_row(status="shares_open"), _et(FULL, 18, 0)) == []


@pytest.mark.parametrize("session", [None, {"right": "X", "short_strike": 1.0,
                                            "long_strike": 2.0, "status": "open"}])
def test_no_session_or_a_bad_right_no_lines(session):
    assert chart.overlay_lines(session) == []


# -------------------------------------------------------------------------------- states
@pytest.mark.parametrize("d, close", [(FULL, (16, 0)), (HALF, (13, 0))])
@pytest.mark.parametrize("status, at, want", [
    ("open", (11, 0), "open"),
    ("entering", (10, 31), "open"),                  # filled in part: a spread is held
    ("open", "before", "open"),                      # one second before the close
    ("open", "close", "expiring"),                   # at the bell, not yet classified
    ("expiry_pending", "after", "expiring"),         # classified: provisional
    ("expiry_pending", "night", "expiring"),         # overnight: classified isn't booked
    ("error", (11, 0), "open"),                      # an error day still holding
    ("error", "after", "expiring"),                  # ... past the bell
    ("closed", (11, 0), "settled"),                  # Alpaca liquidated it: booked
    ("settled", "night", "settled"),                 # the expiry booking
    ("shares_open", "after", "open"),                # the delivered share lot is held
])
def test_the_state_follows_the_plans_close(d, close, status, at, want):
    hh, mm = close
    now = {"before": _et(d, hh - 1, 59, 59), "close": _et(d, hh, mm),
           "after": _et(d, hh, 4, 30), "night": _et(d, 21, 0)}.get(at) \
        if isinstance(at, str) else _et(d, *at)
    s = chart.session_state(_row(day=d, status=status), now)
    assert s["state"] == want and s["status"] == status
    assert s["close_time"] == _et(d, hh, mm) and s["entry_time"] == _et(d, 10, 30, 12)


@pytest.mark.parametrize("d", [FULL, HALF])
@pytest.mark.parametrize("row", [None, "skipped", "missed", "pending"])
def test_nothing_held_is_no_position(d, row):
    r = None if row is None else _row(day=d, status=row, qty=0)
    assert chart.session_state(r, _et(d, 11, 0)) is None


@pytest.mark.parametrize("d", [FULL, HALF])
def test_an_entry_working_with_no_fill_is_open_with_no_lines(d):
    s = chart.session_state(_row(day=d, status="entering", qty=0), _et(d, 10, 30, 5))
    assert s["state"] == "open" and s["held"] is False
    assert chart.overlay_lines(s) == []


def test_the_banner_marks_a_pin_or_a_share_day_only():
    pin = _row(status="expiry_pending", held_to_expiry={"kind": "pin"})
    assert chart.session_state(pin, _et(FULL, 16, 5))["banner"] == "pin"
    assert chart.session_state(_row(status="shares_open"), _et(FULL, 18, 0))["banner"] == "shares"
    otm = _row(status="expiry_pending", held_to_expiry={"kind": "otm"})
    assert chart.session_state(otm, _et(FULL, 16, 5))["banner"] is None
    assert chart.session_state(_row(), _et(FULL, 11, 0))["banner"] is None


def test_a_row_on_a_day_without_a_plan_never_crashes():
    s = chart.session_state(_row(day=date(2026, 12, 25)), _et(date(2026, 12, 25), 11, 0))
    assert s["close_time"] is None and s["state"] == "open"


# ---------------------------------------------------------------------------- the hooks
@pytest.mark.asyncio
async def test_the_strategy_hooks_read_todays_row(monkeypatch):
    from app.strategies.qqq_credit_spread import store
    strat = QqqCreditSpreadStrategy()
    assert strat.chart_symbols == ("QQQ",)

    async def get_session(key, day):
        assert key == strat.key and day == FULL
        return _row()
    monkeypatch.setattr(store, "get_session", get_session)
    session = await strat.chart_session(FULL)
    assert session["state"] in ("open", "expiring")       # by the wall clock
    assert [x["kind"] for x in await strat.chart_overlay(session)] == ["short", "long",
                                                                        "breakeven"]

    async def none(key, day):
        return None
    monkeypatch.setattr(store, "get_session", none)
    assert await strat.chart_session(FULL) is None


@pytest.mark.asyncio
async def test_through_the_router_the_lines_and_state_reach_the_response(monkeypatch):
    """The endpoint's own path (#221): QQQ is overlaid, its state and lines are ours."""
    from app.routers import chart as router
    from app.services import strategy_positions
    from app.strategies.qqq_credit_spread import store

    async def get_session(key, day):
        return _row(day=day)

    async def live(strat, as_of):
        return {"unrealized_pnl": 12.5, "realized_pnl": -0.32, "positions": [],
                "approximate": False}
    monkeypatch.setattr(store, "get_session", get_session)
    monkeypatch.setattr(strategy_positions, "live_positions", live)
    body = await router.overlay("QQQ")
    [q] = [s for s in body["strategies"] if s["key"] == "qqq_credit_spread"]
    assert q["state"] in ("open", "expiring")
    assert [x["kind"] for x in q["lines"]] == ["short", "long", "breakeven"]
    assert q["pnl"]["total"] == pytest.approx(12.18)
