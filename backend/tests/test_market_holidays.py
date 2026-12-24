"""NYSE full-day closures are known for every year the calendar claims to cover
(cross-checked against pandas_market_calendars when this was written)."""
from datetime import date

import pytest

from app.services import market

NYSE_2027 = [date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
             date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
             date(2027, 11, 25), date(2027, 12, 24)]


@pytest.mark.parametrize("d", NYSE_2027)
def test_2027_holidays_are_closed(d):
    assert not market._is_trading_day(d)


def test_ordinary_2027_weekday_is_open():
    assert market._is_trading_day(date(2027, 1, 4))


def test_a_year_without_exchange_data_fails_closed():
    """ADR-0027: the shared calendar (exchange_calendars) covers far ahead; past its
    range a weekday is NOT a trading day (it used to fail open)."""
    assert not market._is_trading_day(date(2041, 3, 4))
