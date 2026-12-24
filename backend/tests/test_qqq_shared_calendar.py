"""QQQ's session plan runs on the one NYSE calendar (ADR-0027, app.services.trading_calendar).

The old ``logic._xnys()`` was exchange_calendars' default rolling range, built once per
process: it ended 2027-12-23, so from 2027-12-24 every day would have had no plan and QQQ
would have silently stopped trading. Now: explicit bounds to two years ahead, rebuilt each
ET date, and a day without data fails closed.
"""
from __future__ import annotations

from datetime import date, time, timedelta

import pytest

from app.services import trading_calendar as tc
from app.strategies.qqq_credit_spread import logic as L


@pytest.fixture(autouse=True)
def fresh_calendar():
    """Every test starts and ends with no cached build (a test may build for a pinned
    day or a failure)."""
    tc._reset()
    yield
    tc._reset()


@pytest.mark.parametrize("d", [date(2027, 12, 27), date(2028, 1, 3), date(2028, 6, 1)])
def test_a_day_past_the_old_default_range_has_a_plan(d):
    plan = L.session_plan(d)
    assert plan is not None
    assert plan.open.time() == time(9, 30) and plan.close.time() == time(16, 0)
    assert plan.entry.time() == time(10, 30)


def test_the_plan_matches_the_shared_calendar_on_every_day_it_covers():
    start, end = date(2024, 1, 1), date(2028, 12, 31)
    days = set(tc.sessions(start, end))
    assert date(2028, 6, 1) in days
    d, mismatch = start, []
    while d <= end:
        plan = L.session_plan(d)
        if d in days:
            if (plan is None or plan.open != tc.session_open(d)
                    or plan.close != tc.session_close(d)
                    or plan.early_close != tc.is_early_close(d)):
                mismatch.append(d)
        elif plan is not None:
            mismatch.append(d)
        d += timedelta(days=1)
    assert not mismatch, mismatch[:5]


@pytest.mark.parametrize("d, early", [(date(2026, 12, 24), True), (date(2026, 11, 27), True),
                                      (date(2027, 11, 26), True), (date(2026, 12, 23), False)])
def test_half_days_close_at_1300(d, early):
    plan = L.session_plan(d)
    assert plan.early_close is early
    assert plan.close.time() == (time(13, 0) if early else time(16, 0))
    assert plan.final_close == plan.close - timedelta(minutes=10)


@pytest.mark.parametrize("d", [date(2026, 12, 25), date(2026, 12, 26), date(2027, 1, 1)])
def test_a_holiday_or_weekend_has_no_plan(d):
    assert L.session_plan(d) is None


def test_next_session_day_crosses_the_holiday_weekend():
    assert L.next_session_day(date(2026, 12, 24)) == date(2026, 12, 28)
    assert L.next_session_day(date(2027, 12, 23)) == date(2027, 12, 27)   # past the old end


def test_a_day_the_calendar_has_no_data_for_fails_closed(monkeypatch):
    far = tc.last_day() + timedelta(days=40)
    assert not tc.covered(far)
    assert L.session_plan(far) is None
    assert L.next_session_day(far) is None


def test_a_failed_calendar_build_fails_closed(monkeypatch):
    """No build has ever succeeded: no plan (fail closed), never an exception."""
    def broken(build):
        raise RuntimeError("calendar build broke")
    monkeypatch.setattr(tc, "_build", broken)
    monkeypatch.setattr(tc, "_alert", lambda kind, message: None)
    assert L.session_plan(date(2026, 12, 23)) is None
    assert L.next_session_day(date(2026, 12, 22)) is None


def test_a_failed_rebuild_keeps_the_last_good_build_serving(monkeypatch):
    """ADR-0027: a rebuild failing on the next ET date keeps yesterday's build: the day
    still has its plan (yesterday's build reaches two years ahead)."""
    monkeypatch.setattr(tc, "_today", lambda: date(2026, 12, 23))
    assert L.session_plan(date(2026, 12, 24)) is not None         # a good build
    monkeypatch.setattr(tc, "_today", lambda: date(2026, 12, 24))

    def broken(build):
        raise RuntimeError("calendar build broke")
    monkeypatch.setattr(tc, "_build", broken)
    monkeypatch.setattr(tc, "_alert", lambda kind, message: None)
    plan = L.session_plan(date(2026, 12, 24))
    assert plan is not None and plan.close.hour == 13


def test_a_calendar_that_raises_fails_closed(monkeypatch):
    def boom(d):
        raise RuntimeError("calendar broke")
    monkeypatch.setattr(tc, "session_open", boom)
    assert L.session_plan(date(2026, 12, 23)) is None


def test_the_range_rolls_forward_with_the_date(monkeypatch):
    """Built on 2027-12-01 the calendar reaches 2029-12; the runner never needs a restart."""
    monkeypatch.setattr(tc, "_today", lambda: date(2027, 12, 1))
    assert L.session_plan(date(2029, 6, 1)) is not None
