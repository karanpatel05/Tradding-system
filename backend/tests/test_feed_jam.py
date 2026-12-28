"""One reader that gives up can't jam the shared price feed.

The library's own code runs here (its channels, its reader, its 10 s limit): only the network
socket is a stand-in, ``Socket``, that answers as Tastytrade's server does. Nothing connects."""
from __future__ import annotations

import asyncio
import logging
import re
import selectors
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import anyio
import pytest
import pytest_asyncio
from tastytrade import DXLinkStreamer

from app.broker import orders
from app.marketdata import facade
from app.strategies.qqq_credit_spread.feed import TastytradeSpreadFeed
from app.tastytrade import streamer as st_mod
from app.tastytrade.streamer import TTStreamer


class Jump(selectors.DefaultSelector):
    """The clock of a test's event loop: with nothing to do until the next timer, it is there at
    once. So a busy machine can't make anything late, and a "slow" server costs no time."""

    def __init__(self) -> None:
        super().__init__()
        self.passed = 0.0

    def select(self, timeout=None):
        got = super().select(0)
        if not got and timeout != 0:
            self.passed += timeout or 0.01
        return got


class _JumpingLoops(asyncio.DefaultEventLoopPolicy):
    def new_event_loop(self):
        clock = Jump()
        loop = asyncio.SelectorEventLoop(clock)
        loop.jumping = clock
        loop.time = lambda: 1000.0 + clock.passed
        return loop


@pytest.fixture(scope="module")
def event_loop_policy():
    return _JumpingLoops()


@pytest_asyncio.fixture(autouse=True)
async def _one_clock(monkeypatch):
    """``time`` goes by the loop's clock too."""
    clock = getattr(asyncio.get_running_loop(), "jumping", None)
    if clock is not None:
        monkeypatch.setattr(time, "monotonic", lambda: 1000.0 + clock.passed)
        monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0 + clock.passed)


@dataclass
class Server:
    """How one connection behaves. ``opens``: seconds until a channel opens, None for never."""
    opens: dict = field(default_factory=dict)
    connect: float = 0.0
    fails: Exception | None = None
    prices: bool = True
    quotes: dict = field(default_factory=dict)      # symbol -> (bid, ask), else 0.10 and 0.12
    last: float = 600.0                             # every symbol's last trade
    bars: Callable[[], list[dict]] | None = None    # the candles of a snapshot, else one made up


class Socket:
    def __init__(self, dx, server: Server) -> None:
        self.dx, self.server = dx, server
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[tuple] = []             # (type, channel's name, what)
        self.set_up: set[int] = set()

    async def send_json(self, m: dict) -> None:
        kind, ch = m["type"], m["channel"]
        name = self.dx._channels_reversed.get(ch, "")
        if kind == "SETUP":
            self.inbox.put_nowait({"type": "SETUP", "channel": 0})
        elif kind == "AUTH":
            self.inbox.put_nowait({"type": "AUTH_STATE", "channel": 0, "state": "AUTHORIZED"})
        elif kind == "CHANNEL_REQUEST":
            self.sent.append((kind, name, None))
            if (after := self.server.opens.get(name, 0.0)) is not None:
                asyncio.get_running_loop().call_later(
                    after, self.inbox.put_nowait, {"type": "CHANNEL_OPENED", "channel": ch})
        elif kind == "FEED_SETUP":
            self.set_up.add(ch)
        elif kind == "FEED_SUBSCRIPTION":
            for way in ("add", "remove"):
                for a in m.get(way) or ():
                    self.sent.append((way, name, a["symbol"]))
            for a in m.get("add") or () if self.server.prices else ():
                row = _row(name, a, self.server)
                # Without its FEED_SETUP a channel answers in the full format, and the library's
                # reader dies of it.
                data = [name, row] if ch in self.set_up else [{"eventType": name}]
                self.inbox.put_nowait({"type": "FEED_DATA", "channel": ch, "data": data})

    async def receive_json(self) -> dict:
        got = await self.inbox.get()
        if isinstance(got, Exception):
            raise got
        return got


def _row(name: str, a: dict, server: Server) -> list:
    sym = a["symbol"]
    if name == "Quote":
        return [sym, 0, 0, 0, 0, "Q", 0, "Q", *server.quotes.get(sym, (0.10, 0.12)), 1, 1]
    if name == "Trade":
        return [sym, 0, 0, 0, 0, "Q", 1, "ZERO_UP", False, server.last, 1.0, 1, 1.0, 1.0]
    if name == "Candle" and server.bars:        # newest first, as a snapshot comes
        rows = [b for b in reversed(server.bars()) if b["time"] >= a["fromTime"]]
        return [x for n, b in enumerate(rows) for x in (
            sym, 0, 4 * (n == 0) | 8 * (n == len(rows) - 1), n, b["time"], 0, 1, b["volume"], 1.0, 1.0,
            1.0, 0.0, 0, b["open"], b["high"], b["low"], b["close"])]
    if name == "Candle":                        # the whole snapshot in one candle (begin and end)
        return [sym, 0, 4 | 8, 1, a["fromTime"], 0, 1, 1.0, 1.0, 1.0, 1.0, 0.0, 0, 1.0, 1.0, 1.0, 1.0]
    return []


class Feed(TTStreamer):
    """The streamer, and what the server saw."""

    def __init__(self, *servers: Server) -> None:
        super().__init__()
        self.servers, self.made = list(servers), []         # after the list: healthy ones

    @property
    def sent(self) -> list[tuple]:
        return [m for sock in self.made if sock for m in sock.sent]


@pytest.fixture
def feed(monkeypatch):
    feeds: list[Feed] = []

    def make(*servers: Server) -> Feed:
        f = Feed(*servers)
        feeds.append(f)

        class StandIn(DXLinkStreamer):
            @asynccontextmanager
            async def __asynccontextmanager__(self):
                n = len(f.made)
                server = f.servers[n] if n < len(f.servers) else Server()
                f.made.append(None)
                await asyncio.sleep(server.connect)
                if server.fails:
                    raise server.fails
                self._auth_token = "made up"
                self._websocket = f.made[n] = Socket(self, server)
                async with anyio.create_task_group() as tg:
                    await tg.start(self._reader)
                    tg.start_soon(self._heartbeat)
                    yield self
                    tg.cancel_scope.cancel()

        async def session():
            return SimpleNamespace(client_kwargs={})
        monkeypatch.setattr(st_mod, "DXLinkStreamer", StandIn)
        monkeypatch.setattr(st_mod, "get_tt_session", session)
        monkeypatch.setattr(facade, "_get_streamer", lambda: f)
        return f
    yield make


@pytest.fixture
def fast(monkeypatch):
    """The same rules with short times."""
    for name, value in {"_OPEN_LIMITS": (0.15, 0.3, 0.6), "_TAPE_LIMIT": 0.15, "_SEND_LIMIT": 0.15, "_CONNECT_TIMEOUT": 0.5,
                        "_CLOSE_LIMIT": 0.5}.items():
        monkeypatch.setattr(TTStreamer, name, value)
    monkeypatch.setattr(st_mod.Wait, "STEPS", (0.0, 0.1, 0.2, 0.4))
    monkeypatch.setattr(st_mod, "around_the_entry", lambda: True)
    real = st_mod.Wait.__init__
    monkeypatch.setattr(st_mod.Wait, "__init__", lambda self, what, at_the_entry=10.0, least=0.0: real(
        self, what, at_the_entry, least / 20))


NEVER = Server(opens={"Quote": None, "Trade": None})


async def give_up(work, after: float) -> None:
    """A reader that stops waiting."""
    task = asyncio.create_task(work)
    await asyncio.sleep(after)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def price(f: Feed, symbol: str = "QQQ") -> dict | None:
    """What a reader that asks again gets: a price, on whichever connection."""
    for _ in range(4):
        if q := await f.quote(symbol, timeout=0.5):
            return q
    return None


# --- Emergency stop, with its real closing code and its real times ------------------------

LEG = "XSP261228P00600000"


@pytest.mark.asyncio
@pytest.mark.parametrize("opens, who", [
    (0.05, "nobody"), (3.0, "Kill"), (0.05, "worker"), (None, "Kill"), (None, "worker"), (None, "nobody")])
async def test_emergency_stop_closes_on_the_first_press(feed, monkeypatch, opens, who):
    """The six rows of the design. Kill gives each price 2 s, and each group of legs 6 s."""
    posts = []

    async def submit(sym, side, qty, **_):
        posts.append((sym, side))
        return {"transmitted": True, "order_id": "o1"}

    async def order(method, path, **_):
        return {"status": "filled", "filled_qty": "1"}
    monkeypatch.setattr(orders, "submit_option_order", submit)
    monkeypatch.setattr(orders.ac, "request", order)
    f = feed(Server(opens={"Quote": opens}))
    if who == "worker":                                     # Kill stops one in the middle of its subscribe
        await give_up(f.quote(".OTHER"), 0.02)
    elif who == "nobody":
        await f.quote(".OTHER")
    began = time.monotonic()
    done = await orders._close_guarded_leg(LEG, 1, "buy", began + 6.0)
    assert done["filled"] == 1 and posts == [(LEG, "buy")], done
    assert time.monotonic() - began < 6.0
    await f.teardown()


# --- giving up ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_apps_own_reads_giving_up_first_leaves_no_jam(feed, fast, monkeypatch):
    """The likeliest case: a facade read is the first of its type, the server never answers, and
    the read's limit ends just before the feed's own."""
    monkeypatch.setattr(facade, "_SOURCE_TIMEOUT", 0.1)
    f = feed(NEVER)
    assert await facade.stock_quote("SPY") is None
    assert (await price(f, "SPY"))["bid"] == 0.10
    assert len(f.made) == 2
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [
    lambda f: f.quote("SPY"), lambda f: f.trade_price("SPY"),
    lambda f: f.candles("SPY", "1m", datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)),
    lambda f: _watch(f, "SPY")], ids=["quote", "trade", "candles", "tape"])
async def test_giving_up_at_any_step_leaves_the_feed_working(feed, fast, read):
    """The reader is stopped after 0, 1, 2, ... turns of the loop, connecting included."""
    for steps in range(0, 45, 1):
        f = feed()
        task = asyncio.create_task(read(f))
        for _ in range(steps):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await f.quote("QQQ", timeout=0.5), f"stopped after {steps} turns"
        assert len(f.made) == 1, "a healthy connection is kept"
        await f.teardown()


async def _watch(f: Feed, symbol: str) -> None:
    async with f.listen_ticks([symbol]) as ticks:
        await ticks.next_batch()


@pytest.mark.asyncio
async def test_five_readers_that_gave_up_cost_one_limit_not_five(feed, fast):
    f = feed(NEVER)
    for n in range(5):
        await give_up(f.quote(f"A{n}"), 0.005)
    began = time.monotonic()
    assert await price(f)
    assert time.monotonic() - began < 0.4 and len(f.made) == 2
    await f.teardown()


@pytest.mark.asyncio
async def test_readers_of_one_symbol_share_one_subscribe(feed, fast):
    f = feed(Server(opens={"Quote": 0.05}))
    gone = asyncio.create_task(f.quote("QQQ"))
    others = [asyncio.create_task(f.quote("QQQ")) for _ in range(3)]
    await asyncio.sleep(0.02)
    gone.cancel()
    assert all(await asyncio.gather(*others))
    assert [m for m in f.sent if m[0] == "add"] == [("add", "Quote", "QQQ")]
    await f.teardown()


@pytest.mark.asyncio
async def test_one_connection_for_everyone_who_comes_while_it_is_being_made(feed, fast):
    f = feed(Server(connect=0.1))
    first = asyncio.create_task(f.quote("SPY"))
    await asyncio.sleep(0.03)
    second = asyncio.create_task(f.quote("QQQ"))
    first.cancel()                                          # the one that began it
    assert await second and len(f.made) == 1
    await f.teardown()


# --- a new connection starts clean --------------------------------------------------------

@pytest.mark.asyncio
async def test_after_a_reconnect_a_new_subscribe_works(feed, fast):
    f = feed(Server(opens={"Quote": None}))
    waiting = [asyncio.create_task(f.quote(s)) for s in ("A", "B", "C")]
    await asyncio.sleep(0.05)
    began = time.monotonic()
    await f.teardown()                                      # in the middle of their subscribes
    assert await asyncio.gather(*waiting) == [None] * 3     # they end at once, not after their limits
    assert time.monotonic() - began < 0.1
    assert await f.quote("X", timeout=0.5) and len(f.made) == 2
    await f.teardown()


@pytest.mark.asyncio
async def test_a_call_that_ends_late_says_nothing_about_the_new_connection(feed, fast):
    """Its symbol isn't subscribed there, so the next reader must ask for it."""
    f = feed()
    assert await f._ensure()
    old, release = f._dx, asyncio.Event()

    async def slow(cls, symbols, **_):
        try:
            await release.wait()
        except asyncio.CancelledError:                      # a library call that ends in its own time
            await release.wait()
    old.subscribe = slow
    reader = asyncio.create_task(f.quote("QQQ", timeout=0))
    await asyncio.sleep(0.02)
    f.made[0].inbox.put_nowait(ConnectionError("socket closed by server"))
    await asyncio.sleep(0.02)
    assert await f._ensure() and f._dx is not old
    release.set()
    assert await reader is None
    assert "QQQ" not in f._link().subscribed["Quote"]
    assert await f.quote("QQQ", timeout=0.5) and ("add", "Quote", "QQQ") in f.made[1].sent
    await f.teardown()


@pytest.mark.asyncio
async def test_after_a_reconnect_qqqs_own_read_gets_the_new_prices_of_the_right_contracts(
        feed, fast, monkeypatch):
    """From the socket, through the library and the cache, to what QQQ prices its order from."""
    day, short, long = date(2026, 12, 23), "QQQ261223P00600000", "QQQ261223P00599000"
    a, b = ".QQQ261223P600", ".QQQ261223P599"
    f = feed(Server(quotes={a: (0.44, 0.48), b: (0.20, 0.22)}),
             Server(quotes={a: (0.61, 0.65), b: (0.30, 0.34)}))
    qqq = TastytradeSpreadFeed()
    qqq._streamer_syms = {day: {short: a, long: b}}
    monkeypatch.setattr(qqq, "_streamer", lambda: f)

    async def read():
        got = await qqq.option_quotes([short, long], day, max_age=1.0)
        return {occ: (q["bid"], q["ask"]) for occ, q in got.items()}
    assert await read() == {short: (0.44, 0.48), long: (0.20, 0.22)}
    f.made[0].inbox.put_nowait(ConnectionError("socket closed by server"))
    await asyncio.sleep(1.1)                                # down for longer than a price may be old
    assert f._dx is None
    before = time.time()
    assert await read() == {short: (0.61, 0.65), long: (0.30, 0.34)}
    assert len(f.made) == 2
    for sym in (a, b):                                      # the time it came in, not the old one
        assert before <= f.cached_quote(sym)[1] <= time.time()
    await f.teardown()


# --- candles and the tape -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_candles_nobody_waits_for_are_unsubscribed_after_their_subscribe(feed, fast):
    f = feed(Server(opens={"Candle": 0.08}))
    start = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)
    reader = asyncio.create_task(f.candles("SPY", "1m", start))
    while not f.sent:                                       # until its channel is being opened
        await asyncio.sleep(0)
    reader.cancel()
    await asyncio.gather(reader, return_exceptions=True)
    end = time.monotonic() + 2
    while len(f.sent) < 3 and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert [m[0] for m in f.sent if m[1] == "Candle"] == ["CHANNEL_REQUEST", "add", "remove"]
    bars = await f.candles("QQQ", "1m", start)
    assert len(bars) == 1 and bars[0]["symbol"] == "QQQ" and len(f.made) == 1
    await f.teardown()


@pytest.mark.asyncio
async def test_a_tape_that_never_opens_costs_only_its_own_viewers(feed, fast):
    f = feed(Server(opens={"TimeAndSale": None}))
    assert await f.quote("QQQ")
    for _ in range(2):                                      # the second viewer isn't kept waiting
        began = time.monotonic()
        async with f.listen_ticks(["SPY"]) as ticks:
            assert ticks.gapped and await ticks.next_batch() == []
    assert time.monotonic() - began < 0.05
    assert await f.quote("SPY") and len(f.made) == 1
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("opens", [None, 0.25], ids=["never", "too late"])
async def test_a_viewer_that_keeps_asking_for_a_dead_tape_costs_main_one_limit(feed, fast, caplog, opens):
    """Too late is the worse case: the library then takes the channel for ready, skips its setup,
    and its reader dies of the answer. So the tape isn't asked for again on that connection."""
    f = feed(Server(opens={"TimeAndSale": opens}))
    f._too_slow["Trade"] = 2                                # others' longer limits aren't the tape's
    assert await f.quote("SPY")

    async def viewer():
        while True:
            async with f.listen_ticks(["SPY"]) as ticks:
                await ticks.next_batch()
            await asyncio.sleep(0.001)
    watching = [asyncio.create_task(viewer()) for _ in range(3)]
    await asyncio.sleep(0.01)
    took = []
    for symbol in ("QQQ", "A", "B", "C"):
        began = time.monotonic()
        assert await f.quote(symbol, timeout=0.5)
        took.append(time.monotonic() - began)
        await asyncio.sleep(0.1)
    # 0.1 s of each is the reader's own look at the prices, every 0.1 s
    assert took[0] < 0.4 and max(took[1:]) < 0.2, took
    assert [m[0] for m in f.sent if m[1] == "TimeAndSale"] == ["CHANNEL_REQUEST"]
    assert len(f.made) == 1 and f.wait.failures == 0 and "TimeAndSale" not in f._too_slow
    assert len([r for r in caplog.records if "off until the next connection" in r.getMessage()]) == 1
    for w in watching:
        w.cancel()
    await asyncio.gather(*watching, return_exceptions=True)
    await f.teardown()


@pytest.mark.asyncio
async def test_a_second_ask_for_a_channel_that_never_opened_ends_by_our_limit(feed, fast, monkeypatch):
    """The library's own event stays unset, and it would wait for it without a limit."""
    monkeypatch.setattr(TTStreamer, "_usable", lambda *_: True)     # as if it were asked again
    f = feed(Server(opens={"TimeAndSale": None}))
    assert await f._ensure()
    for _ in range(2):
        began = time.monotonic()
        async with f.listen_ticks(["SPY"]) as ticks:
            assert await ticks.next_batch() == []
        assert time.monotonic() - began < 0.4
    assert await f.quote("QQQ") and len(f.made) == 1
    await f.teardown()


START = datetime(2026, 12, 23, 14, 30, tzinfo=timezone.utc)
NO_CANDLES = Server(opens={"Candle": None})


@pytest.mark.asyncio
async def test_a_chart_without_candles_costs_nobody_a_price(feed, fast):
    """It gets no bars, at once after the first miss, and the connection stays."""
    f = feed(NO_CANDLES)
    assert await f.quote("QQQ")
    end = time.monotonic() + 0.8
    assert await f.candles("SPY", "1m", START) == []
    while time.monotonic() < end:
        began = time.monotonic()
        assert await f.candles("SPY", "1m", START) == [] and time.monotonic() - began < 0.05
        assert await f.quote(f"S{int(began * 1000)}", timeout=0.5)
        await asyncio.sleep(0.02)
    assert len(f.made) == 1 and f.wait.failures == 0
    f.made[0].inbox.put_nowait(ConnectionError("socket closed by server"))
    await asyncio.sleep(0.02)
    assert len(await f.candles("SPY", "1m", START)) == 1    # the next connection is asked again
    await f.teardown()


@pytest.mark.asyncio
async def test_qqqs_first_hour_bars_may_have_the_connection_replaced(feed, fast, monkeypatch):
    """In the same call, after a chart has already found the channel dead, and with waits."""
    f = feed(NO_CANDLES)
    main, _ = two_feeds(monkeypatch, f)
    assert None not in await bids(main, MAINS)
    assert await f.candles("SPY", "1m", START) == [] and len(f.made) == 1
    end = START + timedelta(minutes=61)
    assert len(await main.minute_bars(START, end)) == 1 and len(f.made) == 2
    assert None not in await bids(main, MAINS) and f.bars_wait.failures == 0
    f.servers = [NO_CANDLES] * 90
    f.made[-1].inbox.put_nowait(ConnectionError("socket closed by server"))
    await asyncio.sleep(0.02)
    before, stop = len(f.made), time.monotonic() + 1.5
    while time.monotonic() < stop:
        assert await main.minute_bars(START, end) == []
        await asyncio.sleep(0.02)
    assert 3 <= len(f.made) - before <= 7 and f.wait.failures == 0
    await f.teardown()


@pytest.mark.asyncio
async def test_a_server_that_is_only_slow_with_candles_still_gives_the_bars(feed, fast, monkeypatch):
    """It always needs longer than the first two limits (in real time: 8 s, against 3 and 6)."""
    f = feed(*[Server(opens={"Candle": 0.45})] * 30)
    main, _ = two_feeds(monkeypatch, f)
    asked = 0
    while not (bars := await main.minute_bars(START, START + timedelta(minutes=61))):
        asked += 1
        assert asked < 6
        assert None not in await bids(main, MAINS)
        await asyncio.sleep(0.25)
    assert len(bars) == 1 and asked == 0 and len(f.made) == 3
    await f.teardown()


@pytest.mark.asyncio
async def test_away_from_the_entry_a_slow_candle_channel_gets_the_longest_limit_at_once(
        feed, fast, monkeypatch):
    monkeypatch.setattr(st_mod, "around_the_entry", lambda: False)
    f = feed(Server(opens={"Candle": 0.45}))
    main, _ = two_feeds(monkeypatch, f)
    chart = asyncio.create_task(f.candles("SPY", "1m", START))
    await asyncio.sleep(0.05)
    assert None not in await bids(main, MAINS) and not chart.done()     # no quote waits for it
    assert len(await chart) == 1 and len(f.made) == 1
    await f.teardown()


@pytest.mark.asyncio
async def test_replacements_are_limited_for_all_readers_together(feed, fast, monkeypatch):
    """Main and range-edge ask for the same bars, often and at once."""
    f = feed(*[NO_CANDLES] * 90)
    at, real = [], f._drop

    def drop(link):
        at.append(time.monotonic())
        real(link)
    f._drop = drop

    async def reader(strategy):
        stop = time.monotonic() + 2.0
        while time.monotonic() < stop:
            assert await strategy.minute_bars(START, START + timedelta(minutes=61)) == []
            await asyncio.sleep(0.01)
    await asyncio.gather(*(reader(x) for x in two_feeds(monkeypatch, f) for _ in range(2)))
    assert len(at) >= 3 and all(b - a >= 0.25 for a, b in zip(at, at[1:])), at
    await f.teardown()


@pytest.mark.asyncio
async def test_quotes_that_are_about_to_come_are_waited_for_before_a_replacement(feed, fast, monkeypatch):
    """Replaced under them, they would start again on the new connection."""
    f = feed(Server(opens={"Candle": None, "Quote": 0.12}), Server(opens={"Quote": 0.12}))
    main, edge = two_feeds(monkeypatch, f)
    assert await f.candles("SPY", "1m", START) == []        # a chart found the channel dead
    waiting = asyncio.create_task(f.quote(MAINS["QQQ261223P00600000"]))
    await asyncio.sleep(0.03)
    replacing = asyncio.create_task(edge.minute_bars(START, START + timedelta(minutes=61)))
    assert (await waiting)["bid"] == 0.10
    assert len(await replacing) == 1 and len(f.made) == 2
    assert None not in await bids(main, MAINS)
    await f.teardown()


@pytest.mark.asyncio
async def test_a_replacement_asks_for_the_same_prices_again_by_itself(feed, fast, monkeypatch):
    """With nobody looking: QQQ reads its option quotes only once it has its bars."""
    f = feed(NO_CANDLES)
    main, edge = two_feeds(monkeypatch, f)
    assert None not in await bids(main, MAINS) and await main.spot() == 600.0
    await edge.minute_bars(START, START + timedelta(minutes=61))
    await asyncio.sleep(0.05)
    again = {(m[1], m[2]) for m in f.made[1].sent if m[0] == "add" and m[1] != "Candle"}
    assert again == {*(("Quote", s) for s in MAINS.values()), ("Trade", "QQQ")}
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [True, False])
async def test_a_server_slow_on_every_channel_gives_bars_and_quotes_on_the_third_connection(
        feed, fast, monkeypatch, warm):
    """In real time 9 s for each, against 3, 6 and 10: the channels climb the limits together, and
    don't restart each other. Charts and other readers ask all the time."""
    slow = Server(opens={"Quote": 0.5, "Trade": 0.5, "Candle": 0.5})
    first = Server(opens={"Quote": 0.0, "Trade": 0.0, "Candle": 0.5}) if warm else slow
    f = feed(first, *[slow] * 20)
    main, edge = two_feeds(monkeypatch, f)
    if warm:
        assert None not in await bids(main, MAINS) and await main.spot()

    async def crowd(read):
        while True:
            await read()
            await asyncio.sleep(0.05)
    around = [asyncio.create_task(crowd(r)) for r in (
        lambda: f.quote("SPY"), lambda: f.trade_price("SPY"), lambda: f.candles("SPY", "1m", START))]
    began = time.monotonic()

    async def enters(strategy, contracts):
        while not await strategy.minute_bars(START, START + timedelta(minutes=61)):
            await asyncio.sleep(0.25)
        while None in await bids(strategy, contracts):
            await asyncio.sleep(0.05)
        return time.monotonic() - began
    took = await asyncio.gather(enters(main, MAINS), enters(edge, EDGES))
    assert max(took) < 1.6 and len(f.made) == 3, (took, len(f.made))
    for task in around:
        task.cancel()
    await asyncio.gather(*around, return_exceptions=True)
    await f.teardown()


@pytest.mark.asyncio
async def test_a_server_that_ends_every_connection_asked_for_candles_gets_no_storm(feed, fast, monkeypatch):
    """Each brings a price first, so none counts as failed: only QQQ's own wait slows it down."""
    f = feed()
    main, _ = two_feeds(monkeypatch, f)
    assert None not in await bids(main, MAINS)
    real = f._call

    def call(link, cls, what, send):
        if what.startswith("subscribe candles"):
            for sock in f.made:
                if sock is not None and sock.dx is link.dx:
                    asyncio.get_running_loop().call_later(
                        0.01, sock.inbox.put_nowait, ConnectionError("socket closed by server"))
            return real(link, cls, what, lambda _dx: asyncio.sleep(9))
        return real(link, cls, what, send)
    f._call = call
    asked, end = 0, time.monotonic() + 2.0
    while time.monotonic() < end:                           # every 5 s in real time
        assert await main.minute_bars(START, START + timedelta(minutes=61)) == []
        asked += 1
        await asyncio.sleep(0.25)
    assert len(f.made) <= 2 * asked + 1 and asked >= 6, (len(f.made), asked)
    await f.teardown()


@pytest.mark.asyncio
async def test_a_bar_read_ends_with_a_teardown(feed, fast, monkeypatch):
    f = feed(*[NO_CANDLES] * 9)
    main, _ = two_feeds(monkeypatch, f)
    reading = asyncio.create_task(main.minute_bars(START, START + timedelta(minutes=61)))
    while not any(m[1] == "Candle" for m in f.sent):
        await asyncio.sleep(0)
    await f.teardown()
    assert await asyncio.wait_for(reading, 1) == [] and len(f.made) == 1 and f._dx is None


@pytest.mark.asyncio
async def test_a_channel_the_server_closed_is_opened_anew(feed, fast):
    """A closed candle channel that doesn't open again is a dead one, not a dead connection; and a
    closed quote channel is asked for its symbols again."""
    f = feed()
    assert await f.quote("QQQ") and await f.candles("SPY", "1m", START)
    dx, server = f._dx, f.made[0].server
    for name in ("Candle", "Quote"):
        f.made[0].inbox.put_nowait({"type": "CHANNEL_CLOSED", "channel": dx._channels[name]})
    await asyncio.sleep(0.02)
    server.opens = {"Candle": None}
    assert await f.candles("SPY", "1m", START) == [] and f._dx is dx
    assert await f.quote("QQQ") and [m[2] for m in f.sent if m[:2] == ("add", "Quote")] == ["QQQ", "QQQ"]
    await f.teardown()


@pytest.mark.asyncio
async def test_the_last_price_survives_a_replacement(feed, fast, monkeypatch):
    """After the close QQQ reads the last bar, and its last price for the pin check."""
    f = feed(NO_CANDLES, Server(prices=False))
    main, _ = two_feeds(monkeypatch, f)
    assert await main.spot() == 600.0
    await main.minute_bars(START, START + timedelta(minutes=1))
    assert len(f.made) == 2 and f.cached_trade("QQQ")[0] == 600.0
    began = time.monotonic()
    assert await main.spot() == 600.0 and time.monotonic() - began < 3.5
    await f.teardown()


@pytest.mark.asyncio
async def test_option_quotes_never_wait_behind_a_charts_candles(feed, fast, monkeypatch):
    f = feed(*[NO_CANDLES] * 30)
    main, _ = two_feeds(monkeypatch, f)
    charts = [asyncio.create_task(f.candles(s, "1m", START)) for s in ("SPY", "DIA")]
    while not any(m[1] == "Candle" for m in f.sent):
        await asyncio.sleep(0)
    began = time.monotonic()
    assert None not in await bids(main, MAINS)
    assert time.monotonic() - began < 0.14                  # less than the candles' own limit
    await asyncio.gather(*charts)
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [NO_CANDLES, Server(opens={"Candle": 0.1})], ids=["dead", "slow"])
async def test_a_worker_that_is_stopped_in_a_candle_read_leaves_at_once(feed, fast, server):
    """Its unsubscribe is sent later, by the streamer: a Pause or a shutdown doesn't wait for it."""
    f = feed(server)
    worker = asyncio.create_task(f.candles("QQQ", "1m", START))
    while not f.sent:
        await asyncio.sleep(0)
    began = time.monotonic()
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert time.monotonic() - began < 0.05
    await asyncio.sleep(0.25)
    assert [m[0] for m in f.made[0].sent if m[1] == "Candle"][1:] == ([] if server is NO_CANDLES else ["add", "remove"])
    await f.teardown()


# --- a slow server, and an outage ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_slow_server_is_given_more_time_until_it_answers(feed, fast):
    f = feed(*[Server(opens={"Quote": 0.4}) for _ in range(9)])
    end = time.monotonic() + 3
    while not (q := await f.quote("QQQ", timeout=0.3)) and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert q and len(f.made) == 3                           # 0.15 s and 0.3 s weren't enough, 0.6 s is
    assert f.wait.failures == 0
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [Server(fails=OSError("no route")), NEVER], ids=["connect", "channel"])
async def test_an_outage_is_met_with_waits_and_few_words(feed, fast, caplog, server):
    """Also when the connect works and only the channel doesn't: a connect proves nothing."""
    caplog.set_level(logging.INFO, "trading")
    f = feed(*[server] * 50)
    end, asked, longest = time.monotonic() + 1.5, 0, 0.0
    while time.monotonic() < end:
        began = time.monotonic()
        assert await f.quote("QQQ", timeout=0) is None
        asked += 1
        longest = max(longest, time.monotonic() - began)
        await asyncio.sleep(0.005)
    assert asked > 20 and 3 <= len(f.made) <= 8             # not one connection for each reader
    assert longest < 0.75                                   # the longest limit, never the wait
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(said) == 2 and "waiting" not in said[0], said
    assert re.search(r"waiting between tries .* next one from \d\d:\d\d:\d\d ET", said[1]), said
    f.servers = []                                          # Tastytrade is back
    end = time.monotonic() + 1.0
    while not await f.quote("QQQ", timeout=0.2) and time.monotonic() < end:
        await asyncio.sleep(0.005)
    assert f.wait.failures == 0 and f.wait.left() == 0.0
    assert any("DXLink connect works again after" in r.getMessage() for r in caplog.records)
    await f.teardown()


@pytest.mark.asyncio
async def test_a_connection_that_never_brings_a_price_and_drops_is_a_failure(feed, fast):
    """It connects and opens its channels, but nothing comes: the next one waits, like any other
    failure. One that brought a price is replaced at once, however often it drops."""
    f = feed(*[Server(prices=False)] * 3)
    for n in (1, 2):
        assert await f.quote("QQQ", timeout=0.02) is None and len(f.made) == n
        f.made[-1].inbox.put_nowait(ConnectionError("socket closed by server"))
        await asyncio.sleep(0.02)
    assert f.wait.failures == 2
    assert await f.quote("QQQ", timeout=0.02) is None and len(f.made) == 2      # it waits
    await asyncio.sleep(0.1)
    f.servers = []
    for n in range(3, 8):
        assert await f.quote("QQQ", timeout=0.5) and len(f.made) == n and f.wait.failures == 0
        f.made[-1].inbox.put_nowait(ConnectionError("socket closed by server"))
        await asyncio.sleep(0.02)
    await f.teardown()


@pytest.mark.asyncio
async def test_no_login_isnt_an_outage(monkeypatch, caplog):
    async def none():
        return None
    monkeypatch.setattr(st_mod, "get_tt_session", none)
    f = TTStreamer()
    for _ in range(3):
        assert await f.quote("QQQ") is None
    assert f.wait.failures == 0 and not caplog.records


# --- both QQQ strategies on the one connection ---------------------------------------------

DAY = date(2026, 12, 23)
MAINS = {"QQQ261223P00600000": ".QQQ261223P600", "QQQ261223P00599000": ".QQQ261223P599"}
EDGES = {"QQQ261223P00598000": ".QQQ261223P598", "QQQ261223P00597000": ".QQQ261223P597"}


def server_with(shift: float) -> Server:
    """Every contract has its own price, and every connection too."""
    return Server(quotes={sym: (round(0.10 * n + shift, 2), round(0.10 * n + shift + 0.02, 2))
                          for n, sym in enumerate([*MAINS.values(), *EDGES.values()], 1)})


def two_feeds(monkeypatch, f: Feed) -> tuple[TastytradeSpreadFeed, TastytradeSpreadFeed]:
    """Two of QQQ's own feed objects, as the two strategies have them, on the app's one stream."""
    out = TastytradeSpreadFeed(), TastytradeSpreadFeed()
    for feed_, contracts in zip(out, (MAINS, EDGES)):
        feed_._streamer_syms = {DAY: dict(contracts)}
        monkeypatch.setattr(feed_, "_streamer", lambda: f)
    return out


async def bids(feed_: TastytradeSpreadFeed, contracts: dict) -> list:
    got = await feed_.option_quotes(list(contracts), DAY, max_age=1.0)
    return [got[c]["bid"] if c in got else None for c in contracts]


@pytest.mark.asyncio
async def test_two_strategies_each_get_their_own_prices_over_one_connection(feed, fast, monkeypatch):
    f = feed(server_with(0.0), server_with(1.0))
    main, edge = two_feeds(monkeypatch, f)
    assert await asyncio.gather(bids(main, MAINS), bids(edge, EDGES)) == [[0.1, 0.2], [0.3, 0.4]]
    f.made[0].inbox.put_nowait(ConnectionError("socket closed by server"))
    await asyncio.sleep(1.1)                                # longer than a price may be old
    assert await asyncio.gather(bids(main, MAINS), bids(edge, EDGES)) == [[1.1, 1.2], [1.3, 1.4]]
    adds = [m[2] for m in f.made[1].sent if m[0] == "add"]
    assert len(f.made) == 2 and sorted(adds) == sorted([*MAINS.values(), *EDGES.values()])
    await f.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["gives up", "hangs", "fails"])
async def test_a_read_of_one_that_goes_wrong_leaves_the_other_with_prices(feed, fast, monkeypatch, how):
    f = feed(server_with(0.0), server_with(1.0))
    main, edge = two_feeds(monkeypatch, f)
    assert await bids(main, MAINS) == [0.1, 0.2]
    real = f._dx.subscribe

    async def subscribe(cls, symbols, **kw):
        if symbols[0] not in EDGES.values():
            return await real(cls, symbols, **kw)
        if how == "fails":
            raise ConnectionError("broken pipe")
        await asyncio.sleep(0.05 if how == "gives up" else 60)
        await real(cls, symbols, **kw)
    f._dx.subscribe = subscribe
    if how == "gives up":
        await give_up(bids(edge, EDGES), 0.02)
    else:
        assert await bids(edge, EDGES) == [None, None] or how == "fails"
    began = time.monotonic()
    got = await bids(main, MAINS)
    # Given up, nothing is lost; else the connection was replaced, and main has the new prices.
    # A price from before it can still be served while it is fresh enough.
    assert None not in got and time.monotonic() - began < 0.6
    assert len(f.made) == (1 if how == "gives up" else 2)
    assert None not in await bids(edge, EDGES)
    await f.teardown()


@pytest.mark.asyncio
async def test_how_long_main_is_without_new_prices_when_range_edges_request_hangs(feed, monkeypatch):
    """With the app's real limits: 3 s until the request is given up, then what is left of main's
    own wait for a fresher price (at most 3 s: it asks for a connection only with its next read),
    then a new connection. The made-up server takes 0.5 s to connect and 0.2 s to open a channel."""
    slow = {"connect": 0.5, "opens": {"Quote": 0.2}}
    f = feed(Server(**slow, quotes=server_with(0.0).quotes), Server(**slow, quotes=server_with(1.0).quotes))
    main, edge = two_feeds(monkeypatch, f)
    assert await bids(main, MAINS) == [0.1, 0.2]
    real = f._dx.subscribe

    async def subscribe(cls, symbols, **kw):
        await (asyncio.sleep(60) if symbols[0] in EDGES.values() else real(cls, symbols, **kw))
    f._dx.subscribe = subscribe
    began = time.monotonic()
    hanging = asyncio.create_task(bids(edge, EDGES))
    while await bids(main, MAINS) != [1.1, 1.2]:
        assert time.monotonic() - began < 9, "main has no new prices"
        await asyncio.sleep(0.05)
    took = time.monotonic() - began
    print(f"main without new prices for {took:.2f} s")
    assert 3.0 < took < 7.5
    await hanging
    await f.teardown()


# --- shutdown -----------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("server", [Server(connect=5.0), NEVER], ids=["connecting", "subscribing"])
async def test_teardown_ends_every_task_even_when_its_caller_leaves(feed, server):
    f = feed(server)
    reader = asyncio.create_task(f.quote("QQQ"))
    await asyncio.sleep(0.05)
    await give_up(f.teardown(), 0)
    assert await asyncio.wait_for(reader, 1) is None
    await asyncio.sleep(0.05)
    assert not f._tasks and f._dx is None and not f._pumps


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", range(0, 8))
async def test_a_teardown_at_any_moment_of_a_connect_leaves_a_feed_that_connects_again(feed, fast, steps):
    """At 0 the connect is cancelled before its first step, so not even its ``finally`` runs.
    (CODE REVIEWER's find: the feed then waited for that connect for good.)"""
    f = feed()
    reader = asyncio.create_task(f.quote("QQQ", timeout=0.0))
    for _ in range(steps):
        await asyncio.sleep(0)
    await f.teardown()
    await asyncio.wait_for(reader, 1)
    assert await price(f)
    await f.teardown()
