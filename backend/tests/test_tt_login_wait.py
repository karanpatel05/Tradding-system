"""During an outage the app decides when to try Tastytrade again, not an open dashboard.

The library's own login code runs; its network is a made-up server that counts the logins."""
from __future__ import annotations

import asyncio
import functools
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.auth.routes import connect
from app.broker import status
from app.config import get_settings
from app.marketdata import facade
from app.services.market_stream import market_stream
from app.tastytrade import session as tt
from app.tastytrade import streamer as st_mod
from app.tastytrade.session import NotConnected, Wait
from tests.test_qqq_spread_runner import (KEY, PLAN, FakeBroker, FakeClock, FakeFeed, day_bars,
                                          make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

REAL_CAP = tt._cap
HTML = "<html><body>Service unavailable</body></html>"


class Tastytrade:
    """A made-up server. ``now`` is the clock the waits are measured on."""

    def __init__(self) -> None:
        self.now, self.up, self.delay = 1000.0, False, 0.0
        self.connects_up = self.refuses = False
        self.raises: Exception | None = None
        self.asked: list[tuple] = []
        self.logins: list[float] = []
        self.connects: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append((self.now, request.url.path))
        if request.url.path == "/oauth/token":
            self.logins.append(self.now)
            await asyncio.sleep(self.delay)
            if self.raises:
                raise self.raises
            if self.refuses:
                return httpx.Response(400, json={"error_code": "invalid_grant",
                                                 "error_description": "Grant revoked"})
            if self.up:
                return httpx.Response(200, json={"access_token": "made-up", "expires_in": 900})
        elif request.url.path == "/api-quote-tokens":
            self.connects.append(self.now)
            if self.connects_up:
                return httpx.Response(200, json={"data": {"token": "made-up"}})
        return httpx.Response(503, text=HTML)


@pytest.fixture
def server(monkeypatch):
    s = Tastytrade()
    monkeypatch.setattr(tt, "_now", lambda: s.now)
    monkeypatch.setattr(tt, "_cap", lambda: 300.0)
    monkeypatch.setattr(tt, "Session", functools.partial(tt.Session, transport=httpx.MockTransport(s)))
    # allow_one_try() asks isinstance(): the partial isn't a class
    monkeypatch.setattr(tt, "allow_one_try", lambda: tt._session and tt._session.wait.press())
    monkeypatch.setattr(get_settings(), "tt_provider_secret", "made-up")
    monkeypatch.setattr(get_settings(), "tt_refresh_token", "made-up")
    monkeypatch.setattr(st_mod, "_streamer", None)
    monkeypatch.setattr(facade, "_chains", {})
    monkeypatch.setattr(status, "_cache", {"result": None, "at": 0.0})
    monkeypatch.setattr(status, "_inflight", None)
    monkeypatch.setattr(status, "_note_result", lambda _: None)
    tt.reset_tt_session()
    yield s
    tt.reset_tt_session()


async def dashboard() -> None:
    """What an open dashboard asks for, all at once, plus the badge."""
    st = st_mod.get_streamer()
    start = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)

    market_stream.keep_alive()                              # as the account page does every 2 s
    if market_stream._task:
        await market_stream._task

    async def tape():
        async with st.listen_ticks(["QQQ"]) as ticks:
            assert await ticks.next_batch() == []
    got = await asyncio.gather(
        facade.stock_quotes(["SPY", "QQQ", "DIA", "IWM", "VIXY"]), facade.chain_strikes("QQQ"),
        facade.index_quote("XSP"), st.candles("QQQ", "1m", start), st.candles("SPY", "5m", start), tape(), tape())
    assert got[1:5] == [[], None, [], []]
    await status.probe()


async def open_for(server: Tastytrade, seconds: int) -> None:
    for _ in range(seconds):
        await dashboard()
        server.now += 1.0


@pytest.mark.asyncio
async def test_an_open_dashboard_costs_a_handful_of_logins_in_an_hour(server, caplog):
    began = server.now
    await open_for(server, 3600)
    after = [t - began for t in server.logins]
    assert after[:11] == [0, 0, 1, 3, 8, 18, 38, 68, 128, 248, 548]     # then every 5 minutes
    assert len(after) == 21 and server.connects == []
    assert st_mod.get_streamer().wait.failures == 0         # a failed login isn't a failed connect too
    said = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("trading.t")]
    assert len(said) == 2 and "waiting between tries" in said[1].getMessage(), said
    server.up = True
    server.now += 300.0
    await dashboard()
    assert any("login works again after 21 failures" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_while_qqq_may_enter_the_wait_stays_short(server, monkeypatch):
    monkeypatch.setattr(tt, "_cap", lambda: 30.0)
    began = server.now
    await open_for(server, 600)
    assert [t - began for t in server.logins][:9] == [0, 0, 1, 3, 8, 18, 38, 68, 98]
    assert len(server.logins) == 25
    server.up, back = True, server.now
    for _ in range(31):
        await dashboard()
        if tt._session.session_expiration:
            break
        server.now += 1.0
    assert tt._session.session_expiration and server.now - back <= 30


@pytest.mark.asyncio
async def test_a_refused_login_is_left_alone_at_any_hour(server, monkeypatch):
    """Tastytrade blocks an address after many of them, and trying again can't fix it."""
    monkeypatch.setattr(tt, "_cap", lambda: 10.0)
    server.refuses, began = True, server.now
    await open_for(server, 700)
    assert [t - began for t in server.logins] == [0, 0, 300, 600]
    assert "invalid_grant" in status._cache["result"]
    await status.probe(force=True)                          # a press still may, once a minute
    assert len(server.logins) == 5
    for _ in range(300):
        await status.probe(force=True)
        server.now += 1.0
    assert len(server.logins) == 9
    tt.reset_tt_session()                                   # and new credentials start afresh
    server.refuses, server.up = False, True
    await (await tt.get_tt_session()).refresh()


@pytest.mark.asyncio
async def test_one_refusal_after_another_failure_does_not_cost_the_entry(server, clock):
    """A 503 at 10:29:00 and a refusal at 10:29:01 must not mean no login until 10:34. Only the
    second refusal in a row does."""
    session, tries = await tt.get_tt_session(), []

    async def until(at):
        while clock.t < et(at):
            if not session.resting():
                n = len(server.logins)
                try:
                    await session.refresh()
                except NotConnected:
                    pass
                tries.extend([clock.t.strftime("%M:%S")] * (len(server.logins) - n))
            await clock.sleep(1.0)
    clock.t = et("10:29:00")
    session.wait.failures = 1                               # so the 503 isn't the first
    await until("10:29:01")
    server.refuses = True
    session.wait.failures = 1
    await until("10:29:02")
    server.refuses, server.up = False, True
    await until("10:29:10")
    assert tries[:2] == ["29:00", "29:01"] and session.wait.failures == 0, tries
    server.refuses, session.session_expiration = True, 0.0
    began = len(tries)
    await until("10:39:00")
    assert len(tries) - began == 3, tries[began:]           # at once, once more, and after 5 minutes


@pytest.mark.asyncio
@pytest.mark.parametrize("answers, wait", [
    (["down", "refused"], 1.0), (["refused", "refused"], 300.0), (["refused", "down", "refused"], 2.0),
    (["refused", "down", "refused", "refused"], 300.0)])
async def test_five_minutes_only_after_two_refusals_in_a_row(server, answers, wait):
    session = await tt.get_tt_session()
    for answer in answers:
        server.now += session.wait.left()
        server.refuses = answer == "refused"
        with pytest.raises(NotConnected):
            await session.refresh()
    assert len(server.logins) == len(answers) and session.wait.left() == wait
    server.refuses, server.up = False, True                 # and then it works
    server.now += wait - 0.5
    with pytest.raises(NotConnected):
        await session.refresh()
    server.now += 0.5
    await session.refresh()
    assert session.wait.failures == session.wait.refusals == 0


@pytest.mark.asyncio
async def test_a_long_wait_from_the_night_ends_in_the_morning(server, monkeypatch):
    await open_for(server, 400)
    asked = len(server.logins)                              # the last at 248 s, the next due at 548 s
    await open_for(server, 20)
    assert len(server.logins) == asked
    monkeypatch.setattr(tt, "_cap", lambda: 30.0)           # 09:15
    await dashboard()
    assert len(server.logins) == asked + 1


@pytest.mark.asyncio
async def test_everyone_shares_one_login_and_one_who_leaves_does_not_end_it(server):
    server.delay, server.up = 0.05, True
    session = await tt.get_tt_session()
    first = asyncio.create_task(session.refresh())
    await asyncio.sleep(0.01)
    others = [asyncio.create_task(session.refresh(force=n % 2 == 0)) for n in range(20)]
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(*others)
    assert len(server.logins) == 1 and session.session_token == "made-up"


@pytest.mark.asyncio
async def test_twenty_readers_share_one_attempt_that_fails(server):
    server.delay = 0.05
    readers = [asyncio.create_task(st_mod.get_streamer().quote(f"S{n}")) for n in range(20)]
    await asyncio.sleep(0.02)
    readers[0].cancel()                                     # the one that began it
    assert await asyncio.gather(*readers[1:]) == [None] * 19
    assert len(server.logins) == 1


@pytest.mark.asyncio
async def test_connect_starts_one_try_not_a_burst(server):
    await open_for(server, 100)                             # the last try at 68 s, the next due at 128 s
    asked = len(server.logins)
    said = await asyncio.gather(*(status.probe(force=True) for _ in range(10)))
    assert len(server.logins) == asked + 1
    assert all("Service unavailable" in s for s in said)    # the real reason, not "wait"
    state = dict(status._cache)
    for _ in range(4):                                      # pressed again and again
        said = await status.probe(force=True)
        assert re.fullmatch(r"waiting: next try at \d\d:\d\d:\d\d ET", said)
        assert "next try at" in status.explain(said)
        server.now += 1.0
    assert status._cache == state                           # an answer, not a new state
    server.now -= 4.0
    pressed = await connect()
    assert not pressed.connected and "next try at" in pressed.reason
    server.now += 4.0
    assert len(server.logins) == asked + 1
    server.now += 1.0
    server.up = True
    assert await status.probe(force=True) == "ok" and len(server.logins) == asked + 2
    assert tt._session.wait.failures == 0
    for _ in range(4):
        assert await status.probe(force=True) == "ok"
    assert len(server.logins) == asked + 2                  # that login is still fresh


@pytest.mark.asyncio
async def test_the_status_check_counts_each_real_failure_once(server, monkeypatch):
    counted = []
    monkeypatch.setattr(status, "_note_result", counted.append)
    session = await tt.get_tt_session()

    async def check() -> str:                               # as after five minutes
        return await status._ensure_task(False)
    said = [await check() for _ in range(5)]
    assert len(server.logins) == len(counted) == 2          # its own two tries, then only waits
    assert all("Service unavailable" in s for s in said)    # the last known state
    server.now += 300.0
    with pytest.raises(NotConnected):
        await session.refresh()                             # somebody else's try fails
    for _ in range(3):
        await check()
    assert len(server.logins) == 3 and len(counted) == 3    # that is news, once
    server.now += 300.0
    server.up = True
    assert await check() == "ok" and counted[-1] == "ok"


@pytest.mark.asyncio
async def test_a_failed_check_while_the_login_is_valid_holds_up_nobody(server, connection):
    server.up = server.connects_up = True
    st = st_mod.get_streamer()
    assert await st._ensure()
    server.up, server.now = False, server.now + 300.0
    for _ in range(4):
        assert "ok" != await status._ensure_task(False)
    session = await tt.get_tt_session()
    assert session.wait.left() > 0 and not session.resting()
    await session.refresh()                                 # a reader: no wait, no error
    assert await st._ensure() and len(connection) == 1      # the feed is still the same one
    connection[-1].prices.put_nowait(a_price())
    await asyncio.sleep(0.01)
    await drop(connection)
    assert await st._ensure() and len(connection) == 2      # and it reconnects at once
    await st.teardown()


@pytest.mark.asyncio
async def test_ten_presses_after_a_refusal_and_then_new_credentials(server):
    server.refuses = True
    for _ in range(10):
        await status.probe(force=True)
        server.now += 1.0
    assert len(server.logins) == 2                          # the first, and once more at once
    server.refuses, server.up = False, True
    tt.reset_tt_session()                                   # as saving new credentials does
    assert await status.probe(force=True) == "ok" and len(server.logins) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [None, httpx.ReadTimeout(""), httpx.ConnectTimeout("")],
                         ids=["our limit", "read", "connect"])
async def test_the_badge_is_back_a_minute_after_a_login_that_hung(server, monkeypatch, how):
    """Its result is asked for again at every look, not kept for five minutes; the wait decides."""
    server.delay, server.raises = 0.0 if how else 60.0, how
    session = await tt.get_tt_session()
    monkeypatch.setattr(type(session), "LOGIN_LIMIT", 0.05)
    assert await status.probe(force=True) == status.TIMEOUT_RESULT
    assert status.explain(status._cache["result"]) == "Tastytrade didn't answer in time."
    server.raises = None
    server.delay, server.up, server.now = 0.0, True, server.now + 60.0
    assert await status.probe() == status.TIMEOUT_RESULT    # the last known, and a check begins
    await status._inflight
    assert await status.probe() == "ok"


@pytest.mark.asyncio
async def test_new_credentials_are_tried_at_once(server):
    await open_for(server, 100)
    tt.reset_tt_session()
    server.up = True
    await (await tt.get_tt_session()).refresh()
    assert server.logins[-1] == server.now


@pytest.mark.asyncio
async def test_a_price_connection_that_fails_after_a_good_login_waits_too(server):
    server.up, began = True, server.now
    await open_for(server, 400)
    assert [t - began for t in server.connects] == [0, 0, 1, 3, 8, 18, 38, 68, 128, 248]
    assert len(server.logins) == 1


@pytest.mark.asyncio
async def test_a_login_that_never_answers_ends_and_counts(server, monkeypatch):
    server.delay = 60.0
    session = await tt.get_tt_session()
    monkeypatch.setattr(type(session), "LOGIN_LIMIT", 0.05)
    with pytest.raises(NotConnected, match="^timeout$"):
        await session.refresh()
    for _ in range(3):
        with pytest.raises(NotConnected):
            await session.refresh()
    assert len(server.logins) == 2 and session.wait.failures == 2


@pytest.mark.parametrize("at, most", [
    ("2026-12-28 09:14:59", 300), ("2026-12-28 09:15:00", 30), ("2026-12-28 10:24:59", 30),
    ("2026-12-28 10:25:00", 10), ("2026-12-28 10:39:59", 10), ("2026-12-28 10:40:00", 30),
    ("2026-12-28 14:59:59", 30), ("2026-12-28 15:00:00", 300), ("2026-12-27 10:30:00", 300),
    ("2026-12-24 10:30:00", 10),                            # a half day
    ("2026-12-25 10:30:00", 10)])                           # a holiday: no calendar, a few tries more
def test_the_most_it_waits_depends_on_when_somebody_asks(monkeypatch, at, most):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(at).replace(tzinfo=tz)
    monkeypatch.setattr(tt, "datetime", Clock)
    monkeypatch.setattr(tt, "_now", lambda: 0.0)
    wait = Wait("made up")
    for _ in range(12):
        wait.failed()
    assert wait.left() == most


def test_after_an_hour_the_day_waits_two_minutes_but_never_around_the_entry(monkeypatch):
    now, cap = [0.0], [30.0]
    monkeypatch.setattr(tt, "_now", lambda: now[0])
    monkeypatch.setattr(tt, "_cap", lambda: cap[0])
    wait = Wait("made up")
    while now[0] < 3500:
        wait.failed()
        now[0] += 30.0
    assert wait.left() == 0.0
    now[0] = 3600.0
    wait.failed()
    assert wait.left() == 120.0
    for cap[0], want in ((10.0, 10.0), (300.0, 300.0), (30.0, 120.0)):      # 10:25, the evening
        assert wait.left() == want
    wait.ok()
    for _ in range(12):
        wait.failed()
    assert wait.left() == 30.0                              # a new outage starts afresh


@pytest.mark.asyncio
async def test_with_a_healthy_login_it_asks_exactly_what_it_asked_before(server, connection, monkeypatch):
    """Two hours with a dashboard, the badge's check and a login that lasts 15 minutes: the same
    requests at the same moments as with the library's own session, which the app had until now.
    One difference: a check within 5 s of a good login doesn't log in a second time."""
    server.up = server.connects_up = True
    monkeypatch.setattr(facade, "_CHAIN_TTL", 0.0)

    async def two_hours() -> list[tuple]:
        server.now, server.asked = 1000.0, []
        monkeypatch.setattr(st_mod, "_streamer", None)
        monkeypatch.setattr(tt.time, "time", lambda: server.now)
        tt.reset_tt_session()
        for n in range(0, 7200, 5):
            session = await tt.get_tt_session()
            await asyncio.gather(st_mod.get_streamer()._ensure(), facade.chain_strikes("QQQ"),
                                 session._get("/api-quote-tokens"))
            if n % 300 == 0:
                await status._ensure_task(False)
            server.now += 5.0
        await st_mod.get_streamer().teardown()
        return server.asked
    ours = await two_hours()
    monkeypatch.setattr(tt, "Session", functools.partial(tt._SdkSession, transport=httpx.MockTransport(server)))
    theirs = await two_hours()
    logins, once = [], []
    for at, path in theirs:
        again = path == "/oauth/token" and bool(logins) and at - logins[-1] < 5.0
        if path == "/oauth/token" and not again:
            logins.append(at)
        if not again:
            once.append((at, path))
    print("HEALTHY requests", len(ours), "before", len(theirs), "logins", len(logins))
    assert ours == once and 0 <= len(theirs) - len(once) <= 9 and len(ours) > 2800


@pytest.mark.asyncio
async def test_down_when_the_app_starts_and_back_without_a_restart(server, connection):
    await open_for(server, 900)
    assert not connection and status._cache["result"] != "ok"
    server.up = server.connects_up = True
    back = server.now
    while not await st_mod.get_streamer()._ensure():
        server.now += 1.0
    assert server.now - back <= 300                         # at night; in the day: the tests below
    assert await status._ensure_task(False) == "ok" and status.is_ready_cached()
    await st_mod.get_streamer().teardown()


# --- the price connection, and QQQ's entry ------------------------------------------------

@pytest.fixture
def connection(monkeypatch):
    """The library's connection without its socket: it asks for its token, then stays up."""
    made = []

    class StandIn:
        def __init__(self, session) -> None:
            self.session, self.prices, self.kill = session, asyncio.Queue(), asyncio.Event()

        async def __aenter__(self):
            await self.session._get("/api-quote-tokens")
            self._ctx = self._up()
            return await self._ctx.__aenter__()

        async def __aexit__(self, *exc):
            return await self._ctx.__aexit__(*exc)

        @asynccontextmanager
        async def _up(self):
            made.append(self)

            async def reader():
                await self.kill.wait()
                raise ConnectionError("socket closed by server")
            async with asyncio.TaskGroup() as group:
                task = group.create_task(reader())
                yield self
                task.cancel()

        async def listen(self, cls):
            while cls is st_mod.Quote:
                yield await self.prices.get()
            await asyncio.Event().wait()
    monkeypatch.setattr(st_mod, "DXLinkStreamer", StandIn)
    return made


def a_price():
    return st_mod.Quote.model_construct(event_symbol="QQQ", bid_price=1.0, ask_price=1.1,
                                        bid_size=1, ask_size=1)


async def drop(made: list) -> None:
    made[-1].kill.set()
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_connection_that_worked_comes_back_at_once_one_that_never_did_waits(server, connection):
    server.up = server.connects_up = True
    st = st_mod.get_streamer()
    for _ in range(4):
        assert await st._ensure()
        connection[-1].prices.put_nowait(a_price())
        await asyncio.sleep(0.01)
        assert st.cached_quote("QQQ")[0]["bid"] == 1.0
        await drop(connection)
    assert len(connection) == 4 and st.wait.failures == 0
    assert await st._ensure()                               # up, but no price
    await drop(connection)
    assert await st._ensure()                               # once more at once
    await drop(connection)
    assert not await st._ensure() and len(connection) == 6
    server.now += 1.0
    assert await st._ensure()
    await st.teardown()


def et(at: str) -> datetime:
    return datetime.combine(PLAN.day, datetime.strptime(at, "%H:%M:%S").time(), PLAN.open.tzinfo)


@pytest.fixture
def clock(server, monkeypatch):
    """A simulated day from 00:00 ET, with the real limits."""
    clock = FakeClock(et("00:00:00"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.t.astimezone(tz)
    monkeypatch.setattr(tt, "_cap", REAL_CAP)
    monkeypatch.setattr(tt, "datetime", Clock)
    monkeypatch.setattr(tt, "_now", lambda: clock.t.timestamp())
    return clock


@pytest.mark.asyncio
async def test_after_a_long_bad_night_the_short_limits_apply_at_once(server, clock, connection):
    """Quiet connections that drop again and again, and failed logins in between."""
    st = st_mod.get_streamer()
    while clock.t < et("09:14:00"):
        server.up = server.connects_up = clock.t.minute % 20 < 10
        if await st._ensure():
            await drop(connection)
        tt._session.session_expiration = 0.0
        await clock.sleep(20.0)
    server.up = server.connects_up = False
    session = await tt.get_tt_session()
    for wait in (st.wait, session.wait):
        for at, most in (("09:14:59", 300), ("09:15:00", 30), ("10:24:59", 30), ("10:25:00", 10)):
            clock.t = et(at)
            wait.failures, wait._since = 20, clock.t.timestamp()
            wait._began = wait._since                       # the last hour's bad luck, not all night's
            assert wait.left() == most, (wait.what, at)
        clock.t = et("09:14:50")                            # failed then; asked at 09:15:20
        wait._since, clock.t = clock.t.timestamp(), et("09:15:20")
        assert wait.left() == 0.0
        wait._since, clock.t = et("10:24:50").timestamp(), et("10:25:00")
        assert wait.left() == 0.0
    assert st.wait.failures >= 2 and connection


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_at, ready_by", [("10:24:00", "10:29:00"), ("10:28:59", "10:29:09")])
async def test_another_readers_failed_login_holds_up_the_entry_10_seconds_at_most(
        server, clock, connection, failed_at, ready_by):
    """The minute archive, say, has failed all night; Tastytrade is back right after its last try."""
    session = await tt.get_tt_session()
    clock.t = et(failed_at)
    session.wait.failures = 12
    with pytest.raises(NotConnected):
        await session.refresh()
    server.up = server.connects_up = True
    clock.t = et("10:29:00")
    while not await st_mod.get_streamer()._ensure():
        await clock.sleep(1.0)
    assert clock.t <= et(ready_by)
    await st_mod.get_streamer().teardown()


@pytest.mark.asyncio
async def test_a_day_that_is_down_from_0915_to_1500(server, clock):
    """With a reader every second, on an app that had no trouble before."""
    clock.t, session, tries = et("09:15:00"), await tt.get_tt_session(), []
    while clock.t < et("15:00:00"):
        if not session.resting():
            with pytest.raises(NotConnected):
                await session.refresh()
            tries.append(clock.t)
        await clock.sleep(1.0)

    def between(a, b):
        return len([t for t in tries if et(a) <= t < et(b)])
    print("tries", len(tries), between("09:15:00", "10:15:00"), between("10:25:00", "10:40:00"))
    assert between("09:15:00", "10:15:00") <= 126           # every 30 s, and a few at the start
    assert 85 <= between("10:25:00", "10:40:00") <= 91      # every 10 s
    assert between("10:40:00", "15:00:00") <= 131           # every 2 minutes
    assert len(tries) == len(server.logins) <= 360


@pytest.mark.asyncio
@pytest.mark.parametrize("since, ends, slow, within", [
    ("09:00:00", "10:29:30", 0, 15), ("09:00:00", "10:30:30", 0, 15), ("10:20:00", "11:00:00", 0, 35),
    ("09:00:00", "10:29:55", 0, 15), ("09:00:00", "10:31:00", 0, 15),
    ("09:00:00", "11:00:00", 0, 125),                       # after an hour it asks every 2 minutes
    # The last try before the end takes 14.9 s and still fails: that, then 10 s of waiting, and
    # up to 5 s until the runner asks for its bars again.
    ("09:00:00", "10:30:30", 14.9, 30)])
async def test_after_an_outage_qqq_enters_as_soon_as_it_can(server, clock, connection, monkeypatch,
                                                            since, ends, slow, within):
    """QQQ's real entry over a simulated morning; its feed first needs the app's real connect."""
    clock.t, end = et("09:00:00"), et(ends)
    slowed = []

    async def answer(request, real=server.__call__):
        if slow and not slowed and end - timedelta(seconds=11) <= clock.t < end:
            slowed.append(clock.t)
            clock.t += timedelta(seconds=slow)
        return await real(request)
    monkeypatch.setattr(tt, "Session", functools.partial(
        tt.Session.func, transport=httpx.MockTransport(answer)))
    tt.reset_tt_session()

    class Feed(FakeFeed):
        async def connected(self) -> bool:
            server.now = clock.t.timestamp()
            server.up = server.connects_up = not et(since) <= clock.t < end
            if server.connects_up is False and connection and st_mod.get_streamer()._dx:
                await drop(connection)
                tt._session.session_expiration = 0.0
            return await st_mod.get_streamer()._ensure()

        async def option_quotes(self, *a, **kw):
            return await super().option_quotes(*a, **kw) if await self.connected() else {}

        async def spot(self, *a, **kw):
            return await super().spot(*a, **kw) if await self.connected() else None

        async def minute_bars(self, *a):
            return await super().minute_bars(*a) if await self.connected() else []
    feed = Feed(clock, day_bars())
    while clock.t < et("10:28:00"):                         # a dashboard, all morning
        await feed.connected()
        await clock.sleep(1.0)
    broker, sent = FakeBroker(feed), []
    broker.on_submit = lambda _: sent.append(clock.t)
    await run_until(make(clock, feed, broker), clock, end + timedelta(minutes=5))
    start = max(end, PLAN.entry)
    assert sent and start <= sent[0] <= start + timedelta(seconds=within), sent[:1]
    print(f"ENTRY down {since}-{ends}: order sent {(sent[0] - end).total_seconds():.0f} s after the end, "
          f"{(sent[0] - PLAN.entry).total_seconds():.0f} s after 10:30")
    assert bool(slowed) == bool(slow)
    assert (await store.get_session(KEY, PLAN.day))["status"] != "skipped"
    await st_mod.get_streamer().teardown()
