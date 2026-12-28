"""Both QQQ spreads on the app's one real price connection, over the made-up day: the real
runners, range-edge's real gate, QQQ's own feed objects, the real streamer and the library's own
code. Only the socket (``test_feed_jam``) and Alpaca are stand-ins. Nothing connects.

Two clocks: the day's is simulated, and so are the waits between tries. What happens inside a
connection runs in real time with short limits (``fast``), and takes no time of the day."""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.marketdata import facade
from app.strategies.qqq_credit_spread import feed as feed_mod
from app.tastytrade import session as tt
from app.tastytrade import streamer as st_mod
from app.tastytrade.streamer import TTStreamer
from tests import test_feed_jam as jam
from tests.qqq_alpaca_day import _real_sleep
from tests.qqq_two_day import DAY, E_LONG, E_SHORT
from tests.test_feed_jam import Server, fast, feed  # noqa: F401  (fixtures)
from tests.test_qqq_spread_runner import LONG, PLAN, SHORT
from tests.test_qqq_two_days import both  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("armed")

STREAM = {occ: f".{occ[:9]}P{int(occ[-8:]) // 1000}" for occ in (SHORT, LONG, E_SHORT, E_LONG)}
PRICES = {STREAM[SHORT]: (0.80, 0.84), STREAM[LONG]: (0.46, 0.48),
          STREAM[E_SHORT]: (0.24, 0.27), STREAM[E_LONG]: (0.12, 0.14)}
STEPS = tt.Wait.STEPS                       # the app's own waits: ``fast`` shortens them


class StreamFeed(feed_mod.TastytradeSpreadFeed):
    """QQQ's own feed. Its contract names are given: the option chain isn't read here."""

    def __init__(self, stream) -> None:
        super().__init__()
        self._streamer_syms = {DAY: dict(STREAM)}
        self._stream = stream

    def _streamer(self):
        return self._stream


@pytest.fixture
def wired(monkeypatch, feed, fast):         # noqa: F811
    """``wired(day, *servers)``: the day's strategies read over one new connection code object."""
    in_real_time = SimpleNamespace(**{**vars(asyncio), "sleep": _real_sleep})
    for module in (st_mod, feed_mod, jam):
        monkeypatch.setattr(module, "asyncio", in_real_time)
    monkeypatch.setattr(tt.Wait, "STEPS", STEPS)
    monkeypatch.setattr(TTStreamer, "_CANDLE_REST", 0.0)     # it runs on the real clock
    made = []

    def wire(day, *servers: Server) -> jam.Feed:
        clock = day.clock

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now(tz)
        monkeypatch.setattr(tt, "datetime", Clock)
        monkeypatch.setattr(tt, "_now", clock.monotonic)

        def server(**how) -> Server:
            return Server(quotes=PRICES, last=650.4, bars=lambda: [
                b for b in day.bars if b["time"] + 60_000 <= clock.monotonic() * 1000], **how)
        f = feed(*[server(**vars_of(s)) for s in servers], *[server() for _ in range(60)])
        made.append(f)
        for who, build in list(day.runners.items()):
            def with_stream(build=build, who=who):
                r = build()
                day.bars = day.feeds[who].bars
                r.feed = day.feeds[who] = StreamFeed(f)
                return r
            day.runners[who] = with_stream
        return f
    yield wire
    assert len(made) == 2 or not made       # with range-edge and without


def vars_of(s: Server) -> dict:
    return {"opens": s.opens, "connect": s.connect, "fails": s.fails, "prices": s.prices}


def drop(f: jam.Feed) -> None:
    if f.made and f.made[-1] is not None:
        f.made[-1].inbox.put_nowait(ConnectionError("socket closed by server"))


def main_fills(day) -> None:
    """Main's order has rested until now, re-priced as its rules say."""
    for o in day.alpaca.ours("main"):
        if o["status"] == "new":
            net = abs(float(o["limit_price"]))
            day.alpaca.fill(o["id"], 1, {SHORT: 0.40 + net, LONG: 0.40})


def entry_times(day) -> dict[str, list[str]]:
    return {w: [day.clock.now().strptime(o["submitted_at"][11:19], "%H:%M:%S").strftime("%M:%S")
                for o in day.alpaca.ours(w)] for w in ("main", "edge")}


@pytest.mark.asyncio
async def test_a_quiet_day_over_the_real_connection(both, wired):      # noqa: F811
    feeds = []

    async def script(day, _both):
        feeds.append(wired(day))
        day.start()
        await day.until(10, 40)
        await feeds[-1].teardown()
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"} and day.alerts == []
    assert [len(f.made) for f in feeds] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("at", [(10, 29, 0), (10, 29, 40), (10, 30, 2), (10, 31, 0)])
async def test_the_connection_drops(both, wired, at):                   # noqa: F811
    feeds = []

    async def script(day, _both):
        f = wired(day)
        feeds.append(f)
        day.start()
        await day.until(*at)
        drop(f)
        await _real_sleep(0.02)
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"}, day.alerts
    print("DROP", at, entry_times(day), [len(f.made) for f in feeds])


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, jams", [("Quote", 1), ("Quote", 3), ("Candle", 1), ("Candle", 5)])
@pytest.mark.parametrize("at", [(10, 29, 30), (10, 30, 30)])
async def test_a_channel_that_never_opens_while_both_need_prices(both, wired, channel, jams, at):  # noqa: F811
    feeds = []

    async def script(day, _both):
        f = wired(day, Server(), *[Server(opens={channel: None})] * jams)
        feeds.append(f)
        day.start()
        await day.until(*at)
        drop(f)
        await _real_sleep(0.02)
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"}, day.alerts
    print("JAM", channel, jams, at, entry_times(day), [len(f.made) for f in feeds])


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
async def test_one_is_cancelled_in_the_middle_of_a_subscribe(both, wired, who):     # noqa: F811
    """As a Stop or a restart does it, on a connection whose quote channel opens slowly."""
    seen = []
    mine = {STREAM[c] for c in ((SHORT, LONG) if who == "main" else (E_SHORT, E_LONG))}

    async def script(day, with_edge):
        f = wired(day, Server(opens={"Quote": 0.1}))
        day.start()

        async def stop():
            for _ in range(20_000):
                link = f._link()
                if link is not None and any(k == "Quote" and s in mine for k, s in link.joined):
                    seen.append(len(link.joined))
                    await day.stop(who)
                    return
                await _real_sleep(0)
        stopping = asyncio.ensure_future(stop()) if who == "main" or with_edge else None
        await day.until(10, 33)
        if stopping is not None:
            await stopping
            day.start(who)
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert seen and await day.status() == {"main": "open", "edge": "open"}, day.alerts
    print("CANCEL", who, seen, entry_times(day))
