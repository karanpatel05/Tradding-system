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


@pytest.fixture
def on_day(monkeypatch):
    """Pretend today (ET) is ``d``; the cached build is dropped before and after."""
    def set_day(d):
        monkeypatch.setattr(tc, "_today", lambda: d)
    tc._reset()
    yield set_day
    tc._reset()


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


def test_2028_is_covered_now(on_day):
    """The hand list failed closed from 2028; the library has the rules."""
    on_day(date(2026, 12, 24))
    assert tc.is_trading_day(date(2028, 3, 1))
    assert tc.covered(date(2028, 7, 4)) and not tc.is_trading_day(date(2028, 7, 4))
    assert tc.skip_reason(date(2028, 7, 4)) == "exchange holiday"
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


# --- ADR-0027 amendment: rolling explicit bounds, daily rebuild, the +30-day alert ---

def test_built_today_resolves_400_days_ahead_and_the_day_after_the_end_fails_closed(on_day):
    today = date(2026, 12, 24)
    on_day(today)
    assert tc.last_day() == date(2028, 12, 24)
    ahead = today + timedelta(days=400)                   # 2028-01-28, a Friday
    assert tc.covered(ahead) and tc.is_trading_day(ahead)
    assert tc.session_close(ahead).time() == time(16, 0)
    after = tc.last_day() + timedelta(days=1)             # 2028-12-25 → test a weekday
    weekday_after = date(2028, 12, 26)
    assert not tc.covered(after) and not tc.covered(weekday_after)
    assert not tc.is_trading_day(weekday_after)
    assert "no data" in tc.skip_reason(weekday_after)
    assert tc.sessions(date(2028, 12, 20), date(2029, 1, 31))[-1] == date(2028, 12, 22)


def test_the_calendar_is_rebuilt_when_the_et_date_changes(on_day):
    on_day(date(2026, 12, 24))
    tc.is_trading_day(date(2027, 1, 4))
    first = tc._xnys()
    assert tc._xnys() is first                            # same day: cached
    assert not tc.covered(date(2028, 12, 27))
    on_day(date(2026, 12, 28))                            # the next ET date seen
    assert tc._xnys() is not first
    assert tc.covered(date(2028, 12, 27)) and tc.is_trading_day(date(2028, 12, 27))


def test_a_failing_build_fails_closed(on_day, monkeypatch):
    import exchange_calendars as xc
    on_day(date(2026, 12, 24))
    monkeypatch.setattr(xc, "get_calendar", lambda *a, **k: 1 / 0)
    assert not tc.is_trading_day(date(2027, 1, 4))
    assert tc.session_close(date(2027, 1, 4)) is None
    assert tc.sessions(date(2027, 1, 1), date(2027, 1, 31)) == []
    assert tc.skip_reason(date(2027, 1, 4)) == \
        "trading calendar unavailable (build failed; fail closed)"
    assert tc.horizon_problem() is not None


def test_the_horizon_is_fine_today_and_alerts_when_30_days_are_out_of_range(on_day, monkeypatch):
    import asyncio
    from app.services import alerts
    sent = []

    async def fake_alert(kind, message, data=None):
        sent.append((kind, message))
    monkeypatch.setattr(alerts, "send_alert", fake_alert)

    on_day(date(2026, 12, 24))
    assert tc.horizon_problem() is None
    assert asyncio.run(tc.check_horizon()) is None and sent == []

    monkeypatch.setattr(tc, "HORIZON_YEARS", 0)           # the end is today: +30 is out
    tc._reset()
    problem = asyncio.run(tc.check_horizon())
    assert problem and "2027-01-23" in problem
    assert sent and sent[0][0] == "calendar_horizon"


def test_the_morning_check_runs_at_08_00_on_weekdays():
    fri_9 = datetime(2026, 12, 25, 9, 0, tzinfo=tc.ET)
    assert tc._next_check(fri_9) == datetime(2026, 12, 28, 8, 0, tzinfo=tc.ET)
    mon_7 = datetime(2026, 12, 28, 7, 0, tzinfo=tc.ET)
    assert tc._next_check(mon_7) == datetime(2026, 12, 28, 8, 0, tzinfo=tc.ET)


def test_the_2027_12_24_observance_is_kept():
    """Christmas 2027 is a Saturday: NYSE closes Friday 12-24 (no half day that week)."""
    assert not tc.is_trading_day(date(2027, 12, 24))
    assert tc.skip_reason(date(2027, 12, 24)) == "exchange holiday"
    assert not tc.is_early_close(date(2027, 12, 23))


# --- next_session_close / next_session_open (for the frontend, replacing alerts.js) ---

def _et(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=tc.ET)


def test_next_session_on_a_friday_evening_is_monday(on_day):
    on_day(date(2026, 12, 24))
    fri = _et(2027, 1, 8, 18)
    assert tc.next_session_close(fri) == _et(2027, 1, 11, 16)
    assert tc.next_session_open(fri) == _et(2027, 1, 11, 9, 30)


def test_next_session_skips_a_holiday(on_day):
    on_day(date(2026, 12, 24))
    eve = _et(2027, 1, 15, 17)                            # Fri; Mon 01-18 is MLK day
    assert tc.next_session_close(eve) == _et(2027, 1, 19, 16)
    assert tc.next_session_open(eve) == _et(2027, 1, 19, 9, 30)


def test_next_session_on_a_half_day_before_and_after_13(on_day):
    on_day(date(2026, 12, 24))
    before = _et(2026, 12, 24, 11)
    assert tc.next_session_close(before) == _et(2026, 12, 24, 13)
    assert tc.next_session_open(before) == _et(2026, 12, 28, 9, 30)   # 12-25 holiday
    at_13 = _et(2026, 12, 24, 13)                         # strictly after now
    assert tc.next_session_close(at_13) == _et(2026, 12, 28, 16)
    after = _et(2026, 12, 24, 14)
    assert tc.next_session_close(after) == _et(2026, 12, 28, 16)
    early = _et(2026, 12, 24, 8)
    assert tc.next_session_open(early) == _et(2026, 12, 24, 9, 30)


def test_next_session_past_the_calendar_end_is_none(on_day):
    on_day(date(2026, 12, 24))                            # last session 2028-12-22
    late = _et(2028, 12, 22, 17)
    assert tc.next_session_close(late) is None and tc.next_session_open(late) is None
    assert tc.next_session_close(_et(2028, 12, 22, 12)) == _et(2028, 12, 22, 16)


def test_market_status_carries_the_next_session(monkeypatch, on_day):
    from app.services import market
    on_day(date(2026, 12, 24))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 13, 30, tzinfo=tz)
    monkeypatch.setattr(market, "datetime", Clock)
    status = market.get_market_status()
    assert status["next_session_close"] == "2026-12-28T16:00:00-05:00"
    assert status["next_session_open"] == "2026-12-28T09:30:00-05:00"

# --- CODE REVIEWER #218: only a good build is cached; a failure is retried ---

class _Flaky:
    """Stands in for tc._build: raises while ``fail`` is set, else builds for real."""
    def __init__(self, real):
        self.real, self.fail, self.calls = real, True, 0

    def __call__(self, build):
        self.calls += 1
        if self.fail:
            raise OSError("transient")
        return self.real(build)


@pytest.fixture
def clock(monkeypatch):
    import types
    now = [1000.0]
    monkeypatch.setattr(tc, "time_mod", types.SimpleNamespace(monotonic=lambda: now[0]))
    return now


@pytest.fixture
def alerts_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(tc, "_alert", lambda kind, msg: sent.append(kind))
    return sent


def test_one_failure_then_success_trades_the_same_day(on_day, clock, alerts_sent,
                                                      monkeypatch, tmp_path):
    import asyncio
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    from app.db import base
    from app.services import fund_allocation as fa, market

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/cal.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())

    async def equity():
        return 10_000.0
    monkeypatch.setattr(fa, "read_equity", equity)

    day = date(2026, 12, 28)                              # a Monday
    on_day(day)
    flaky = _Flaky(tc._build)
    monkeypatch.setattr(tc, "_build", flaky)

    # 08:00: the build fails -> closed, with the reason, one alert.
    assert not tc.is_trading_day(day)
    assert tc.skip_reason(day) == "trading calendar unavailable (build failed; fail closed)"
    assert market.regular_session_close(day) is None
    assert alerts_sent == ["calendar_build_failed"]
    # Inside the 30 s backoff: no rebuild, still closed, no second alert.
    clock[0] += 10
    assert not tc.is_trading_day(day) and flaky.calls == 1
    # The retry fails again: the backoff doubles (60 s), still one alert.
    clock[0] += 25
    assert not tc.is_trading_day(day) and flaky.calls == 2
    clock[0] += 59
    assert not tc.is_trading_day(day) and flaky.calls == 2
    assert alerts_sent == ["calendar_build_failed"]

    # The library recovers before 09:30: the day trades.
    flaky.fail = False
    clock[0] += 2
    assert tc.is_trading_day(day) and flaky.calls == 3
    assert alerts_sent == ["calendar_build_failed", "calendar_build_recovered"]
    assert market.regular_session_close(day) == datetime(2026, 12, 28, 16, 0, tzinfo=tc.ET)
    snap = asyncio.run(fa.snapshot_for(day, source="scheduler"))   # the 09:30 snapshot
    assert snap is not None and set(snap["allocations"]) >= {"qqq_credit_spread",
                                                             "xsp_iron_fly"}
    assert tc.is_trading_day(day) and flaky.calls == 3             # cached now
    asyncio.run(engine.dispose())


def test_yesterdays_good_build_serves_today_when_the_rebuild_fails(on_day, clock,
                                                                    alerts_sent, monkeypatch):
    on_day(date(2026, 12, 24))
    assert tc.is_trading_day(date(2026, 12, 24))          # a good build on 12-24
    flaky = _Flaky(tc._build)
    monkeypatch.setattr(tc, "_build", flaky)
    on_day(date(2026, 12, 28))                            # the next ET day's rebuild fails
    assert tc.is_trading_day(date(2026, 12, 28))          # ...12-24's build answers
    assert tc.session_close(date(2026, 12, 28)).time() == time(16, 0)
    assert tc.skip_reason(date(2026, 12, 25)) == "exchange holiday"
    assert tc.horizon_problem(date(2026, 12, 28)) is None
    assert alerts_sent == ["calendar_build_failed"] and flaky.calls == 1
    flaky.fail = False
    clock[0] += 31
    tc.is_trading_day(date(2026, 12, 28))
    assert tc._good[0] == date(2026, 12, 28)
    assert alerts_sent == ["calendar_build_failed", "calendar_build_recovered"]
