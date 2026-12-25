"""XSP on the shared XNYS calendar (user 2026-12-24: trade every trading day, half
days included; ARCHITECT ADR-0027). iron_fly/calendar.py's hand list fails closed
from 2028; on the shared calendar a 2028 session trades, and a half day enters at
09:45, stops trying at 12:30 (close - 30) and settles off the 13:00 close.


"""
from __future__ import annotations

from datetime import date, time

import pytest
import pytest_asyncio

from app.strategies.iron_fly import calendar as cal
from tests.test_iron_fly_sim import ET, FakeFeed, SimClock, _clean, at, entry_fills, flat, make


D2028 = date(2028, 1, 4)          # a regular Tuesday
HALF2028 = date(2028, 11, 24)     # the day after Thanksgiving 2028 (13:00 close)


@pytest_asyncio.fixture(autouse=True)
async def _db():
    from app.db.base import init_db
    await init_db()
    await _clean()
    yield
    await _clean()


@pytest.fixture(autouse=True)
def _settlement_activities(scripted_no_activities):
    return scripted_no_activities


def test_2028_is_a_trading_calendar_year():
    assert cal.is_trading_day(D2028) and cal.skip_reason(D2028) is None
    assert cal.close_time(D2028).time() == time(16, 0)
    assert cal.close_time(HALF2028).time() == time(13, 0)
    assert not cal.is_trading_day(date(2028, 11, 23))          # Thanksgiving


@pytest.mark.asyncio
async def test_a_2028_session_enters_and_settles():
    clock = SimClock(at(D2028, 9, 0))
    s = await make(clock, FakeFeed(clock, flat())).run_session(D2028)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert at(D2028, 9, 45) <= s["entry_time"] <= at(D2028, 9, 46)


@pytest.mark.asyncio
async def test_a_2028_half_day_enters_at_0945_and_settles_off_1300():
    clock = SimClock(at(HALF2028, 9, 0))
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(HALF2028)
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert at(HALF2028, 9, 45) <= s["entry_time"] <= at(HALF2028, 9, 46)
    assert s["close_time"].astimezone(ET).time() == time(13, 0)
    assert feed.settle_reads and at(HALF2028, 13, 0) < feed.settle_reads[-1] <= at(HALF2028, 13, 2)


@pytest.mark.asyncio
async def test_a_2028_half_day_data_wait_ends_at_1230():
    clock = SimClock(at(HALF2028, 9, 0))
    feed = FakeFeed(clock, flat(), spot_stale_until=at(HALF2028, 13, 0))
    s = await make(clock, feed).run_session(HALF2028)
    assert s["status"] == "skipped" and "12:30 ET entry cutoff" in s["reason"], s


class _LateOverrideClock(SimClock):
    """Sets the Alpaca morning-check override (an earlier close) once sim time reaches
    ``when``: after the session row, with its library close, was made."""

    def __init__(self, start, when, d, close):
        super().__init__(start)
        self._when, self._d, self._close, self.fired = when, d, close, False

    def now(self):
        t = super().now()
        if not self.fired and t >= self._when:
            from app.services import trading_calendar as tc
            tc.set_alpaca_override(self._d, self._close)
            self.fired = True
        return t


@pytest.fixture
def _clear_override():
    from app.services import trading_calendar as tc
    yield
    tc.clear_alpaca_override(D2028)


@pytest.mark.asyncio
async def test_settlement_reads_off_the_shared_close_when_it_is_earlier(_clear_override):
    """ARCHITECT 12-24: the settlement read and its deadline run off the shared close
    (Alpaca override included), not a stored library close, so they agree with the live
    restart window (shared close + 65 min, ADR-0007)."""
    from app.services import trading_calendar as tc
    early = at(D2028, 14, 0)
    assert tc.library_close(D2028) == at(D2028, 16, 0)
    clock = _LateOverrideClock(at(D2028, 9, 0), at(D2028, 11, 0), D2028, early)
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(D2028)
    assert clock.fired and cal.close_time(D2028) == early
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert s["close_time"] == early
    assert feed.settle_reads and early < feed.settle_reads[-1] <= at(D2028, 14, 2)


@pytest.mark.asyncio
async def test_settlement_deadline_is_shared_close_plus_timeout(_clear_override):
    clock = _LateOverrideClock(at(D2028, 9, 0), at(D2028, 11, 0), D2028, at(D2028, 14, 0))
    feed = FakeFeed(clock, flat(), settle_none=True)
    s = await make(clock, feed).run_session(D2028)
    assert "settlement price unavailable" in (s.get("reason") or ""), s
    # close 14:00 + 60 min: the reads stop by 15:00, well before the library close.
    assert at(D2028, 15, 0) <= feed.settle_reads[-1] <= at(D2028, 15, 1)


class _LateCalendarFailureClock(SimClock):
    """From ``when`` (after the session row, with its 16:00 close, was made) the runner's
    calendar has no close for the day, as after a failed build with no good one or out
    of range (ARCHITECT 12-24), or the lookup raises. Only the runner's view changes:
    the fake feed keeps pricing quotes off the real close."""

    def __init__(self, start, when, monkeypatch, *, raises=False):
        super().__init__(start)
        self._when, self._mp, self._raises, self.fired = when, monkeypatch, raises, False

    def now(self):
        t = super().now()
        if not self.fired and t >= self._when:
            import types
            from app.strategies.iron_fly import runner

            def close_time(d):
                if self._raises:
                    raise RuntimeError("calendar exploded")
                return None
            proxy = types.SimpleNamespace(**{k: getattr(cal, k) for k in dir(cal)
                                             if not k.startswith("__")})
            proxy.close_time = close_time
            self._mp.setattr(runner, "cal", proxy)
            self.fired = True
        return t


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_no_shared_close_settles_at_the_stored_close(monkeypatch, raises):
    clock = _LateCalendarFailureClock(at(D2028, 9, 0), at(D2028, 11, 0), monkeypatch,
                                      raises=raises)
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(D2028)
    assert clock.fired
    assert s["status"] == "settled" and len(entry_fills(s)) == 4, s and s.get("reason")
    assert s["close_time"] == at(D2028, 16, 0)
    assert feed.settle_reads and at(D2028, 16, 0) < feed.settle_reads[-1] <= at(D2028, 16, 2)


@pytest.mark.asyncio
async def test_no_shared_close_deadline_is_stored_close_plus_timeout(monkeypatch):
    clock = _LateCalendarFailureClock(at(D2028, 9, 0), at(D2028, 11, 0), monkeypatch)
    feed = FakeFeed(clock, flat(), settle_none=True)
    s = await make(clock, feed).run_session(D2028)
    assert "settlement price unavailable" in (s.get("reason") or ""), s
    assert at(D2028, 17, 0) <= feed.settle_reads[-1] <= at(D2028, 17, 1)


@pytest.mark.asyncio
async def test_a_failing_close_lookup_logs_once_per_episode(monkeypatch, caplog):
    """CODE REVIEWER #238 nit 2: a raising lookup on every 2 s monitor pass logs one
    traceback for the episode, not one per pass."""
    import logging
    clock = _LateCalendarFailureClock(at(D2028, 9, 0), at(D2028, 11, 0), monkeypatch,
                                      raises=True)
    with caplog.at_level(logging.ERROR, logger="trading.iron_fly"):
        s = await make(clock, FakeFeed(clock, flat())).run_session(D2028)
    assert s["status"] == "settled", s.get("reason")
    hits = [r for r in caplog.records if "close lookup failed" in r.getMessage()]
    assert len(hits) == 1


@pytest.mark.asyncio
async def test_a_lowered_close_is_saved_before_settlement(_clear_override):
    """CODE REVIEWER #238 nit 3: a crash between the lowering and settlement leaves the
    lowered close in the DB for the next start's settlement read."""
    from app.strategies.iron_fly import store
    from tests.test_iron_fly_alpaca import _crash_at
    clock = _LateOverrideClock(at(D2028, 9, 0), at(D2028, 11, 0), D2028, at(D2028, 14, 0))
    r = make(clock, FakeFeed(clock, flat()))
    await _crash_at(r.run_session(D2028), clock, at(D2028, 12, 0))
    saved = await store.get_session(r.key, D2028)
    assert saved["status"] == "open" and saved["close_time"] == at(D2028, 14, 0)


@pytest.mark.asyncio
async def test_alpaca_closed_after_0800_skips_the_entry(_clear_override):
    """CODE REVIEWER #238 nit 4: the morning check can answer after run_session's first
    look; a "closed" answer before 09:45 means no entry."""
    clock = _LateOverrideClock(at(D2028, 8, 0), at(D2028, 8, 30), D2028, None)
    feed = FakeFeed(clock, flat())
    s = await make(clock, feed).run_session(D2028)
    assert clock.fired and s is None
    from app.strategies.iron_fly import store
    assert await store.get_session(make(clock, feed).key, D2028) is None


@pytest.mark.asyncio
async def test_a_never_built_calendar_skip_is_logged_and_alerted_once(monkeypatch):
    """CODE REVIEWER #238 nit 5 / PM 12-24: with no calendar build ever, the day fails
    closed; under the never-skip rule that is never silent: one error log and one alert
    per day, however often run_session is called. A weekend stays quiet."""
    from app.services import trading_calendar as tc
    from app.strategies.iron_fly import store
    alerts: list = []
    clock = SimClock(at(D2028, 9, 0))
    r = make(clock, FakeFeed(clock, flat()), alerts=alerts)
    assert await r.run_session(date(2028, 1, 8)) is None        # a Saturday
    assert alerts == []
    monkeypatch.setattr(tc, "_xnys", lambda: None)
    for _ in range(3):
        assert await r.run_session(D2028) is None
    assert len(alerts) == 1
    kind, msg = alerts[0]
    assert kind == "xsp_fly_day_skipped"
    assert "trading calendar unavailable (build failed; fail closed)" in msg
    assert await store.get_session(r.key, D2028) is None
