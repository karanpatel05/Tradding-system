"""Any mix of slow, dead and closed channels, dropped sockets and refused connects around QQQ's
entry, and then everything healthy again at a random moment: the first-hour bars and both option
quotes always come, soon after that. A failing case prints its seed: FEED_MIX=<seed> runs that one again,
just as it was; FEED_MIX_N=<n> runs more of them.

The library's own code on the stand-in socket of ``test_feed_jam``, with the app's real limits, on a
clock that jumps to the next timer (CODE REVIEWER's): a busy machine can't change a result."""
from __future__ import annotations

import asyncio
import contextvars
import os
import random
import selectors
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import anyio
import pytest
from tastytrade import DXLinkStreamer

from app.marketdata import facade
from app.strategies.qqq_credit_spread.feed import TastytradeSpreadFeed
from app.tastytrade import session as tt
from app.tastytrade import streamer as st_mod
from app.tastytrade.streamer import TTStreamer
from tests.test_feed_jam import DAY, EDGES, MAINS, START, Server, Socket

SEEDS = [int(os.environ["FEED_MIX"])] if "FEED_MIX" in os.environ else list(range(int(os.environ.get("FEED_MIX_N", 40))))
CHANNELS = ("Quote", "Trade", "Candle", "TimeAndSale")
_mine: contextvars.ContextVar = contextvars.ContextVar("feed")


class Jump(selectors.DefaultSelector):
    """Nothing to do until the next timer: be there at once."""
    passed = 0.0

    def select(self, timeout=None):
        got = super().select(0)
        if not got and timeout != 0:
            self.passed += timeout or 0.01
        return got


class Trouble(dict):
    """How long a channel takes to open, asked at the moment it is requested: a new state for each
    every few seconds until ``heals``, then 0.05 s for all."""

    def __init__(self, r: random.Random, began: float, heals: float) -> None:
        super().__init__()
        self.began, self.heals, self.plan = began, heals, {}
        for name in CHANNELS:
            at, plan = 0.0, []
            while at < heals:
                plan.append((at, r.choice([None, None, 0.05, 2.0, 3.5, 5.0, 6.5, 8.0, 9.0])))
                at += r.choice([4.0, 9.0, 17.0, 40.0, 200.0])
            self.plan[name] = plan

    def now(self) -> float:
        return time.monotonic() - self.began

    def get(self, name, _default=None):
        now = self.now()
        if now >= self.heals or name not in self.plan:
            return 0.05
        takes = [d for at, d in self.plan[name] if at <= now][-1]
        return takes


class MixFeed(TTStreamer):
    def __init__(self, seed: int, window: bool) -> None:
        super().__init__()
        r = self.r = random.Random(seed)
        self.trouble = Trouble(r, time.monotonic(), r.choice([r.uniform(5.0, 60.0), r.uniform(60.0, 400.0)]))
        self.window, self.made = window, []


class StandIn(DXLinkStreamer):
    @asynccontextmanager
    async def __asynccontextmanager__(self):
        f = _mine.get()
        n = len(f.made)
        f.made.append(None)
        await asyncio.sleep(0.5)
        if f.trouble.now() < f.trouble.heals and f.r.random() < 0.15:
            raise OSError("no route")
        self._auth_token = "made up"
        self._websocket = f.made[n] = Socket(self, Server(opens=f.trouble))
        async with anyio.create_task_group() as tg:
            await tg.start(self._reader)
            tg.start_soon(self._heartbeat)
            yield self
            tg.cancel_scope.cancel()


@pytest.fixture(autouse=True)
def app(monkeypatch):
    async def session():
        return SimpleNamespace(client_kwargs={})
    monkeypatch.setattr(st_mod, "DXLinkStreamer", StandIn)
    monkeypatch.setattr(st_mod, "get_tt_session", session)
    monkeypatch.setattr(facade, "_get_streamer", lambda: _mine.get())
    monkeypatch.setattr(facade, "others_may", lambda: False)
    monkeypatch.setattr(tt, "_cap", lambda: 10.0 if _mine.get().window else 30.0)


async def crowd(f: MixFeed) -> None:
    """A dashboard, charts and a tape; and what the server does to a connection that is up."""
    async def again(read, every):
        while True:
            try:
                await read()
            except Exception:  # noqa: BLE001 - as the app's own loops do
                pass
            await asyncio.sleep(every)

    async def tape():
        async with f.listen_ticks(["SPY"]) as ticks:
            await ticks.next_batch()

    async def harm():
        while f.trouble.now() < f.trouble.heals:
            await asyncio.sleep(f.r.uniform(2.0, 25.0))
            sock = f.made[-1] if f.made else None
            if sock is None or f.trouble.now() >= f.trouble.heals:
                continue
            if f.r.random() < 0.5:
                sock.inbox.put_nowait(ConnectionError("socket closed by server"))
            else:
                name = f.r.choice(CHANNELS)
                if f._dx is sock.dx and name in getattr(sock.dx, "_subscription_state", {}):
                    sock.inbox.put_nowait({"type": "CHANNEL_CLOSED", "channel": sock.dx._channels[name]})
                    sock.set_up.discard(sock.dx._channels[name])
    readers = [harm()]
    if f.r.random() < 0.7:
        readers += [again(lambda: f.quote("SPY", timeout=1), 1), again(lambda: f.trade_price("SPY", timeout=1), 1),
                    again(tape, 1), again(lambda: facade.bars("SPY", "1m", START), 1.3)]
    async with asyncio.TaskGroup() as group:
        for x in readers:
            group.create_task(x)


async def enters(f: MixFeed, contracts: dict, after: float) -> float:
    """As the runner does: bars every 5 s, then both quotes every second."""
    feed = TastytradeSpreadFeed()
    feed._streamer_syms = {DAY: dict(contracts)}
    feed._streamer = lambda: f
    await asyncio.sleep(after)
    while not await feed.minute_bars(START, START + timedelta(minutes=61)):
        await asyncio.sleep(5)
    while not all(await asyncio.gather(*(f.quote(s, timeout=3) for s in contracts.values()))):
        await asyncio.sleep(1)
    return f.trouble.now()


async def one(seed: int, window: bool) -> tuple[int, float | None, int]:
    """(seed, how long after the server is healthy both have entered, connections)"""
    f = MixFeed(seed, window)
    _mine.set(f)
    around = asyncio.create_task(crowd(f))
    both = [asyncio.create_task(enters(f, c, f.r.uniform(0, 8))) for c in (MAINS, EDGES)]
    await asyncio.wait(both, timeout=(f.trouble.heals + 120))
    late = max(max(0.0, t.result() - f.trouble.heals) if t.done() else float("inf") for t in both)
    for t in (*both, around):
        t.cancel()
    await asyncio.gather(*both, around, return_exceptions=True)
    await f.teardown()
    left = len(f._tasks)
    assert not left, f"seed {seed}: {left} tasks left"
    return seed, late, len(f.made)


@pytest.mark.parametrize("window, within", [(True, 30.0), (False, 60.0)], ids=["10:25 to 10:40", "after 10:40"])
def test_after_any_mix_of_trouble_both_strategies_get_their_prices(monkeypatch, window, within):
    clock = Jump()
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0 + clock.passed)
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0 + clock.passed)
    loop = asyncio.SelectorEventLoop(clock)
    loop.time = time.monotonic

    async def all_of_them():
        return [await asyncio.create_task(one(seed, window)) for seed in SEEDS]
    try:
        got = loop.run_until_complete(all_of_them())
    finally:
        loop.close()
    got.sort(key=lambda x: -x[1])
    print("MIX", "window" if window else "later", len(got), "worst", [(s, round(x, 1), n) for s, x, n in got[:6]])
    assert got[0][1] <= within, f"FEED_MIX={got[0][0]}: {got[0]}"
