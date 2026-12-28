"""Both QQQ spreads on the app's one real price connection, over the made-up day: the real
runners, range-edge's real gate, QQQ's own feed objects, the real streamer and the library's own
code. Only the socket (``test_feed_jam``) and Alpaca are stand-ins. Nothing connects.

Two clocks: the day's is simulated, and so are the waits between tries. What happens inside a
connection runs in real time and takes no time of the day. Its limits are far above what a healthy
connection needs, so a busy machine changes nothing; only a channel that never opens waits them out."""
from __future__ import annotations

import asyncio
from datetime import datetime
from time import monotonic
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
PLENTY = 20.0                               # real seconds for what comes at once on a healthy connection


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
    for name, limit in {"_OPEN_LIMITS": (PLENTY,) * 3, "_TAPE_LIMIT": PLENTY, "_SEND_LIMIT": PLENTY,
                        "_CONNECT_TIMEOUT": PLENTY, "_CLOSE_LIMIT": PLENTY}.items():
        monkeypatch.setattr(TTStreamer, name, limit)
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
        replaced = f.bars_wait.failed

        def for_bars() -> None:
            """The connection is replaced for a strategy's bars: never with a QQQ order working."""
            working = [o["id"] for o in day.alpaca.orders.values() if o["status"] == "new"]
            assert not working, (day.clock.now(PLAN.entry.tzinfo), working)
            f.replacements.append(day.clock.now(PLAN.entry.tzinfo).strftime("%H:%M:%S"))
            replaced()
        f.replacements, f.bars_wait.failed = [], for_bars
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


@pytest.fixture
def jammed(monkeypatch, wired):
    """For channels that never open: that is noticed after a second."""
    monkeypatch.setattr(TTStreamer, "_OPEN_LIMITS", (1.0,) * 3)


async def comes(what: str, there) -> None:
    """Waits for the thing itself, however slow the machine is."""
    since = monotonic()
    while not there():
        assert monotonic() - since < PLENTY, f"never came: {what}"
        await _real_sleep(0)


async def drop(f: jam.Feed) -> None:
    """The server closes the socket, and the app has noticed."""
    link = f._link()
    assert link is not None, "no connection to drop"
    f.made[-1].inbox.put_nowait(ConnectionError("socket closed by server"))
    await comes("the end of the connection", lambda: f._link() is not link)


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
        await drop(f)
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
async def test_a_channel_that_never_opens_while_both_need_prices(both, wired, jammed, channel, jams, at):  # noqa: F811
    feeds = []

    async def script(day, _both):
        f = wired(day, Server(), *[Server(opens={channel: None})] * jams)
        feeds.append(f)
        day.start()
        await day.until(*at)
        await drop(f)
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"}, day.alerts
    print("JAM", channel, jams, at, entry_times(day), [len(f.made) for f in feeds], [f.replacements for f in feeds])


@pytest.mark.asyncio
async def test_a_chart_on_a_dead_candle_channel_never_touches_the_quotes_of_a_working_order(both, wired, jammed):  # noqa: F811
    """The channel dies with the connection at 10:31:30, when main has its bars and its order
    rests. A chart asks every second: it gets nothing, and that connection stays all day."""
    feeds = []

    async def script(day, _both):
        f = wired(day, Server(), *[Server(opens={"Candle": None})] * 20)
        feeds.append(f)
        day.start()
        await day.until(10, 31, 30)
        assert any(o["status"] == "new" for o in day.alpaca.ours("main"))
        await drop(f)
        start = PLAN.open
        for second in range(31, 91):
            assert await f.candles("SPY", "1m", start) == []
            await day.until(10, 31 + second // 60, second % 60)
            for c in (SHORT, LONG):
                assert (await f.quote(STREAM[c]))["bid"] == PRICES[STREAM[c]][0]
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"}, day.alerts
    assert [(len(f.made), f.replacements) for f in feeds] == [(2, []), (2, [])]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
async def test_one_is_cancelled_in_the_middle_of_a_subscribe(both, wired, who):     # noqa: F811
    """As a Stop or a restart does it, on a connection whose quote channel opens slowly."""
    seen = []
    mine = {STREAM[c] for c in ((SHORT, LONG) if who == "main" else (E_SHORT, E_LONG))}

    async def script(day, with_edge):
        f = wired(day, Server(opens={"Quote": 0.1}))
        day.start()

        def subscribing() -> bool:
            link = f._link()
            return link is not None and any(k == "Quote" and s in mine for k, s in link.joined)

        async def stop():
            while not subscribing():             # by 10:33 it has come: the day waits for its reads
                await _real_sleep(0)
            seen.append(len(f._link().joined))
            await day.stop(who)
        stopping = asyncio.ensure_future(stop()) if who == "main" or with_edge else None
        already = len(seen)
        try:
            await day.until(10, 33)
            if stopping is not None:
                assert len(seen) == already + 1, f"{who} never subscribed, so it was never stopped"
                await stopping
                day.start(who)
        finally:
            if stopping is not None:
                stopping.cancel()
        await day.until(10, 40)
        main_fills(day)
        await day.until(10, 45)
        await f.teardown()
    day = await both(script, main=("rest",))
    assert len(seen) == (2 if who == "main" else 1) and await day.status() == {"main": "open", "edge": "open"}, day.alerts
    print("CANCEL", who, seen, entry_times(day))
