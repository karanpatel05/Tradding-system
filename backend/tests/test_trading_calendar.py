"""The shared NYSE calendar (ADR-0027): exchange_calendars XNYS, cross-checked against
the hand lists it replaced (the iron fly's 2024-2027 holidays and early closes)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from app.services import trading_calendar as tc

# The hand lists from strategies/iron_fly/calendar.py before ADR-0027 (NYSE Group
# calendar, incl. the January 9, 2025 national day of mourning), kept as a cross-check.
HOLIDAYS = {
    2024: {date(2024, 1, 1), date(2024, 1, 15), date(2024, 2, 19), date(2024, 3, 29),
           date(2024, 5, 27), date(2024, 6, 19), date(2024, 7, 4), date(2024, 9, 2),
           date(2024, 11, 28), date(2024, 12, 25)},
    2025: {date(2025, 1, 1), date(2025, 1, 9), date(2025, 1, 20), date(2025, 2, 17),
           date(2025, 4, 18), date(2025, 5, 26), date(2025, 6, 19), date(2025, 7, 4),
           date(2025, 9, 1), date(2025, 11, 27), date(2025, 12, 25)},
    2026: {date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
           date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
           date(2026, 11, 26), date(2026, 12, 25)},
    2027: {date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
           date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
           date(2027, 11, 25), date(2027, 12, 24)},
}
EARLY_CLOSES = {
    2024: {date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)},
    2025: {date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)},
    2026: {date(2026, 11, 27), date(2026, 12, 24)},
    2027: {date(2027, 11, 26)},
}


def _days(year):
    d = date(year, 1, 1)
    while d.year == year:
        yield d
        d += timedelta(days=1)


@pytest.mark.parametrize("year", sorted(HOLIDAYS))
def test_every_day_matches_the_hand_lists(year):
    for d in _days(year):
        hand_trades = d.weekday() < 5 and d not in HOLIDAYS[year]
        assert tc.is_trading_day(d) is hand_trades, d
        if hand_trades:
            want = time(13, 0) if d in EARLY_CLOSES[year] else time(16, 0)
            close = tc.session_close(d)
            assert close.time() == want and close.tzinfo is not None, d
            assert tc.is_early_close(d) is (d in EARLY_CLOSES[year]), d
            assert tc.session_open(d).time() == time(9, 30), d
        else:
            assert tc.session_close(d) is None and tc.session_open(d) is None


def test_the_carter_day_of_mourning_and_this_half_day():
    assert not tc.is_trading_day(date(2025, 1, 9))
    assert tc.skip_reason(date(2025, 1, 9)) == "exchange holiday"
    assert tc.session_close(date(2026, 12, 24)).time() == time(13, 0)
    assert tc.skip_reason(date(2026, 12, 24)) is None
    assert tc.skip_reason(date(2026, 12, 26)) == "weekend"


def test_2028_is_covered_now():
    """The hand list failed closed from 2028; the library has the rules."""
    assert tc.is_trading_day(date(2028, 3, 1))
    assert not tc.is_trading_day(date(2028, 12, 25))
    assert tc.is_early_close(date(2028, 11, 24))          # the day after Thanksgiving


def test_outside_the_range_fails_closed_and_warns_once(caplog):
    tc._warned.discard(2041)
    with caplog.at_level("ERROR", logger="trading.calendar"):
        assert not tc.is_trading_day(date(2041, 3, 4))
        assert not tc.is_trading_day(date(2041, 3, 5))
        assert tc.session_close(date(2041, 3, 4)) is None
    assert sum("2041" in r.getMessage() for r in caplog.records) == 1
    assert "no data" in tc.skip_reason(date(2041, 3, 4))
    assert not tc.covered(date(1999, 12, 31)) and not tc.is_trading_day(date(1999, 12, 31))


def test_sessions_lists_half_days_and_skips_holidays():
    days = tc.sessions(date(2026, 12, 21), date(2026, 12, 31))
    assert date(2026, 12, 24) in days and date(2026, 12, 25) not in days
    assert len(days) == 8
    assert tc.sessions(date(2041, 1, 1), date(2041, 1, 31)) == []


def test_the_market_status_closes_a_half_day_at_13(monkeypatch):
    from app.services import market

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 13, 30, tzinfo=tz)
    monkeypatch.setattr(market, "datetime", Clock)
    status = market.get_market_status()
    assert status["session"] == "after_hours" and status["is_open"] is False
    assert status["regular_close_et"] == "13:00" and status["early_close"] is True
