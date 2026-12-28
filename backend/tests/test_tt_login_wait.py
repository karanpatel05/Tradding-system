"""During an outage the app decides when to try Tastytrade again, not an open dashboard.

The library's own login code runs; its network is a made-up server that counts the logins."""
from __future__ import annotations

import asyncio
import functools
import logging
from datetime import datetime, timezone

import httpx
import pytest

from app.broker import status
from app.config import get_settings
from app.marketdata import facade
from app.tastytrade import session as tt
from app.tastytrade import streamer as st_mod
from app.tastytrade.session import NotConnected, Wait

HTML = "<html><body>Service unavailable</body></html>"


class Tastytrade:
    """A made-up server. ``now`` is the clock the waits are measured on."""

    def __init__(self) -> None:
        self.now, self.up, self.delay = 1000.0, False, 0.0
        self.logins: list[float] = []
        self.connects: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            self.logins.append(self.now)
            await asyncio.sleep(self.delay)
            if self.up:
                return httpx.Response(200, json={"access_token": "made-up", "expires_in": 900})
        elif request.url.path == "/api-quote-tokens":
            self.connects.append(self.now)
        return httpx.Response(503, text=HTML)       # also every connect: only logins can work


@pytest.fixture
def server(monkeypatch):
    s = Tastytrade()
    monkeypatch.setattr(tt, "_now", lambda: s.now)
    monkeypatch.setattr(tt, "_entry_hours", lambda: False)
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
    start = datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc)

    async def tape():
        async with st.listen_ticks(["QQQ"]) as ticks:
            assert await ticks.next_batch() == []
    got = await asyncio.gather(
        facade.stock_quotes(["SPY", "QQQ", "DIA", "IWM", "VIXY"]), facade.chain_strikes("QQQ"),
        facade.index_quote("XSP"), st.candles("QQQ", "1m", start), st.candles("SPY", "5m", start), tape())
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
    assert after[:5] == [0, 5, 20, 80, 380]                 # then every 5 minutes
    assert len(after) == 15 and server.connects == []
    said = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("trading.t")]
    assert len(said) == len(after)                          # one line for each, no more


@pytest.mark.asyncio
async def test_while_qqq_may_enter_the_wait_stays_short(server, monkeypatch):
    monkeypatch.setattr(tt, "_entry_hours", lambda: True)
    began = server.now
    await open_for(server, 600)
    assert [t - began for t in server.logins][:5] == [0, 5, 20, 50, 80]
    assert len(server.logins) == 22
    server.up, back = True, server.now
    for _ in range(31):
        await dashboard()
        if tt._session.session_expiration:
            break
        server.now += 1.0
    assert tt._session.session_expiration and server.now - back <= 30


@pytest.mark.asyncio
async def test_a_long_wait_from_the_night_ends_in_the_morning(server, monkeypatch):
    await open_for(server, 400)
    asked = len(server.logins)                              # at 380 s: next one is due at 680 s
    await open_for(server, 20)
    assert len(server.logins) == asked
    monkeypatch.setattr(tt, "_entry_hours", lambda: True)   # 09:15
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
async def test_connect_starts_one_try_not_a_burst(server):
    await open_for(server, 100)                             # tries at 0, 5, 20 and 80 s
    asked = len(server.logins)
    said = await asyncio.gather(*(status.probe(force=True) for _ in range(10)))
    assert len(server.logins) == asked + 1
    assert all("Service unavailable" in s for s in said)    # the real reason, not "wait"
    for _ in range(4):                                      # pressed again and again
        await status.probe(force=True)
        server.now += 1.0
    assert len(server.logins) == asked + 1
    server.now += 1.0
    server.up = True
    assert await status.probe(force=True) == "ok" and len(server.logins) == asked + 2
    assert tt._session.wait.failures == 0
    for _ in range(4):
        assert await status.probe(force=True) == "ok"
    assert len(server.logins) == asked + 2                  # that login is still fresh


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
    assert [t - began for t in server.connects] == [0, 5, 20, 80, 380]
    assert len(server.logins) <= 2                          # the badge's own check, every 5 minutes


@pytest.mark.asyncio
async def test_a_login_that_never_answers_ends_and_counts(server, monkeypatch):
    server.delay = 60.0
    session = await tt.get_tt_session()
    monkeypatch.setattr(type(session), "LOGIN_LIMIT", 0.05)
    with pytest.raises(NotConnected, match="TimeoutError"):
        await session.refresh()
    with pytest.raises(NotConnected):
        await session.refresh()
    assert len(server.logins) == 1 and session.wait.failures == 1


@pytest.mark.parametrize("at, short", [
    ("2026-12-28 09:14", False), ("2026-12-28 09:15", True), ("2026-12-28 14:59", True),
    ("2026-12-28 15:00", False), ("2026-12-27 12:00", False)])
def test_the_hours_of_the_short_wait(monkeypatch, at, short):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(at).replace(tzinfo=tz)
    monkeypatch.setattr(tt, "datetime", Clock)
    monkeypatch.setattr(tt, "_now", lambda: 0.0)
    wait = Wait()
    for _ in range(6):
        wait.failed()
    assert wait.left() == (30.0 if short else 300.0)
