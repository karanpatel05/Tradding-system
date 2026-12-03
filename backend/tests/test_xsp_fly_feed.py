"""Offline XSP chain and settlement-value tests for the live TastytradeFeed: the chain
keeps only PM-settled XSP contracts, and the settlement value is a post-close index
print or, failing that, the day's daily close (no network)."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from tastytrade import instruments

from app.strategies.iron_fly.feed import Spot, TastytradeFeed
from app.tastytrade import session

ET = ZoneInfo("America/New_York")
EXPIRY = date(2026, 11, 20)
CLOSE = datetime(2026, 11, 20, 21, tzinfo=timezone.utc)             # 16:00 ET, as stored
CLOSE_ET = CLOSE.astimezone(ET)


def _option(right, strike, **overrides):
    data = {
        "symbol": f"XSP   261120{right}{int(strike * 1000):08d}",
        "instrument_type": "Equity Option", "active": True, "root_symbol": "XSP",
        "underlying_symbol": "XSP", "expiration_date": EXPIRY, "exercise_style": "European",
        "option_type": right, "shares_per_contract": 100, "strike_price": strike,
        "settlement_type": "PM", "option_chain_type": "Standard", "expiration_type": "Weekly",
        "stops_trading_at": CLOSE, "market_time_instrument_collection": "Cash Settled Index Option",
        "days_to_expiration": 0, "is_closing_only": False,
    }
    return instruments.Option(**{**data, **overrides})


@pytest.mark.asyncio
async def test_xsp_chain_keeps_pm_settled_xsp_contracts_only(monkeypatch):
    chain = {EXPIRY: [
        _option("P", 660), _option("C", 660),
        _option("P", 661, settlement_type="AM"),        # AM-settled: not the 0DTE PM series
        _option("P", 662, root_symbol="SPX"),           # another root in the chain
    ]}
    monkeypatch.setattr(session, "get_tt_session", AsyncMock(return_value=object()))
    monkeypatch.setattr(instruments, "get_option_chain", AsyncMock(return_value=chain))
    contracts = await TastytradeFeed().contracts("XSP", EXPIRY)
    assert [(c.right, c.strike, c.symbol, c.occ) for c in contracts] == [
        ("C", 660.0, ".XSP261120C660", "XSP   261120C00660000"),
        ("P", 660.0, ".XSP261120P660", "XSP   261120P00660000"),
    ]


@pytest.mark.asyncio
async def test_settlement_uses_a_post_close_index_print_on_the_day(monkeypatch):
    from app.marketdata import facade
    feed = TastytradeFeed()
    monkeypatch.setattr(feed, "spot", lambda t: Spot(661.37, CLOSE + timedelta(seconds=2)))
    bars = AsyncMock()
    monkeypatch.setattr(facade, "bars", bars)
    now = CLOSE_ET + timedelta(minutes=1)
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE_ET, now) == 661.37
    bars.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", [datetime(2026, 11, 20, tzinfo=timezone.utc),
                                   datetime(2026, 11, 20, tzinfo=ET)],
                         ids=["utc_midnight", "et_midnight"])
async def test_settlement_falls_back_to_the_daily_close_with_a_stored_utc_close(monkeypatch, stamp):
    """A later start (recover_stale) passes the close read back from the DB (UTC) and a
    next-day clock: the pre-close print is ignored and the day's daily bar is used."""
    from app.marketdata import facade
    feed = TastytradeFeed()
    monkeypatch.setattr(feed, "spot", lambda t: Spot(659.0, CLOSE - timedelta(minutes=5)))
    prev = stamp - timedelta(days=1)
    bars = AsyncMock(return_value=[{"time": int(prev.timestamp() * 1000), "close": 650.0},
                                   {"time": int(stamp.timestamp() * 1000), "close": 661.42}])
    monkeypatch.setattr(facade, "bars", bars)
    now = datetime(2026, 11, 23, 8, tzinfo=ET)
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE, now) == 661.42
    assert bars.await_args.args[:2] == ("XSP", "1d")


@pytest.mark.asyncio
async def test_settlement_is_none_before_the_close_or_when_unavailable(monkeypatch):
    from app.marketdata import facade
    feed = TastytradeFeed()
    monkeypatch.setattr(feed, "spot", Mock(return_value=None))
    monkeypatch.setattr(facade, "bars", AsyncMock(return_value=[]))
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE, CLOSE - timedelta(seconds=1)) is None
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE, CLOSE + timedelta(hours=1)) is None
    monkeypatch.setattr(facade, "bars", AsyncMock(side_effect=TimeoutError()))
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE, CLOSE + timedelta(hours=1)) is None


@pytest.mark.asyncio
async def test_settlement_bar_dates_are_fixed_zone_not_close_dt_zone(monkeypatch):
    """With an ET close_dt (the calendar fallback), a bar stamped at UTC midnight of d+1
    must not date to d: bars are dated in UTC."""
    from app.marketdata import facade
    feed = TastytradeFeed()
    monkeypatch.setattr(feed, "spot", Mock(return_value=None))
    nxt = datetime(2026, 11, 21, tzinfo=timezone.utc)
    day = datetime(2026, 11, 20, tzinfo=timezone.utc)
    bars = AsyncMock(return_value=[{"time": int(nxt.timestamp() * 1000), "close": 999.0},
                                   {"time": int(day.timestamp() * 1000), "close": 661.42}])
    monkeypatch.setattr(facade, "bars", bars)
    now = datetime(2026, 11, 21, 8, tzinfo=ET)
    assert await feed.settlement_price("XSP", EXPIRY, CLOSE_ET, now) == 661.42
