"""One shared DXLink websocket for the whole app. Quote/Trade events are pumped into
in-memory caches (subscribe once per symbol, read many); Candle events serve history.
All failures degrade to None/[] - the facade decides about fallback. DXFeed keeps
serving last-known quotes after hours, which is the point of this migration.

A reader may stop waiting at any moment (a time limit, a stopped worker).
That never stops a call to the library half way: the calls and the connecting run in the
streamer's own tasks, one after the other, and readers only wait beside them. The streamer
alone decides when a call has taken too long; the connection is then dropped, and everything
that belongs to it with it (``_Link``)."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import anyio
from tastytrade import DXLinkStreamer
from tastytrade.dxfeed import Candle, Quote, TimeAndSale, Trade

from app.tastytrade.session import NotConnected, Session, Wait, around_the_entry, get_tt_session

logger = logging.getLogger("trading.tt_streamer")


def _accept_fractional_trade_sizes() -> None:
    """SDK 12.4.1 types Trade.size/day_volume as int, but Tastytrade sends fractional
    values (e.g. dayVolume 19189452.77). The SDK silently skips events that fail
    validation, so EVERY live Trade was dropped and 'last' froze at the previous
    session's trade. Relax both fields to float. Remove once the SDK is fixed."""
    changed = False
    for name in ("size", "day_volume"):
        field = Trade.model_fields.get(name)
        if field is not None and field.annotation == (int | None):
            field.annotation = float | None
            changed = True
    if changed:
        Trade.model_rebuild(force=True)
    # Some trades lack a contemporaneous bid, ask or sale-condition string.
    # The SDK otherwise discards the entire print, including its price and size.
    if TimeAndSale.model_fields["size"].annotation is int:
        TimeAndSale.model_fields["size"].annotation = float | None
        for name in ("bid_price", "ask_price", "exchange_sale_conditions"):
            field = TimeAndSale.model_fields[name]
            field.annotation = field.annotation | None
        TimeAndSale.model_rebuild(force=True)


_accept_fractional_trade_sizes()

_INTERVALS = {"1m": "1m", "5m": "5m", "15m": "15m", "1d": "1d"}


def _num(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


class TickSubscription:
    """One browser's ordered buffer. A gap ends this subscription."""

    QUEUE_LIMIT = 4096
    BATCH_LIMIT = 256

    def __init__(self) -> None:
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue(self.QUEUE_LIMIT)
        self.gapped = False
        self.tape_off: asyncio.Event | None = None      # set when the connection without a tape ends

    def publish(self, tick: dict) -> None:
        if self.gapped:
            return
        try:
            self._queue.put_nowait(tick)
        except asyncio.QueueFull:
            self.invalidate()

    def invalidate(self) -> None:
        if not self.gapped:
            self.gapped = True
            while not self._queue.empty():
                self._queue.get_nowait()
            self._queue.put_nowait(None)

    async def next_batch(self) -> list[dict]:
        first = await self._queue.get()
        if first is None:
            return []
        batch = [first]
        while len(batch) < self.BATCH_LIMIT and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch


class _Link:
    """One connection, and all that ends with it."""

    def __init__(self, dx) -> None:
        self.dx = dx
        # SDK 12.x race: a channel is marked ready on CHANNEL_OPENED, BEFORE its FEED_SETUP is
        # sent, so a concurrent 2nd subscribe can go out first; the server then answers in FULL
        # format and the SDK reader dies (KeyError: 0). Calls are rare (once per symbol), so
        # those of one channel go one after the other. Different channels don't wait for each
        # other: QQQ's quotes never stand behind a chart's candles. Only the streamer's own
        # tasks ever hold these.
        self.locks: dict[str, asyncio.Lock] = {}
        self.calls: set[asyncio.Task] = set()                   # running, or waiting for the lock
        self.joined: dict[tuple[str, str], asyncio.Task] = {}   # one subscribe per type and symbol
        self.subscribed: dict[str, set[str]] = {"Quote": set(), "Trade": set()}
        self.opened: set[str] = set()                           # channels the server has opened
        self.dead: set[str] = set()                             # channels it does without
        self.opening: set[asyncio.Task] = set()                 # quote and trade channels under way
        self.over = asyncio.Event()                             # dropped, or replaced

    def forget_closed(self) -> None:
        """The server can close a channel. The library then forgets it, and asks for it anew."""
        known = getattr(self.dx, "_subscription_state", None)
        if known is not None:
            for name in [n for n in self.opened if n not in known]:
                self.opened.discard(name)
                self.subscribed.get(name, set()).clear()


class TTStreamer:
    # How long the server may take to open a channel. The first limit leaves a reader with 6 s,
    # such as the closing code, time for a second connection. It rises for a channel that keeps
    # missing it, or a server that is only slow would be dropped just before every answer. The
    # library itself gives up after 10 s.
    _OPEN_LIMITS = (3.0, 6.0, 10.0)
    # The connection goes on without these two when they don't open: the browser's tape, until the
    # next connection, and candles (``candles``). Those get the last limit: only other candle readers
    # wait behind them. Around QQQ's entry its bars may be the ones that wait, so there they get
    # each in turn: right after the channel is back, a long try still waits for the answer to a
    # request from before, but a server that is only slow must get one now and then.
    _TAPE_LIMIT = 3.0
    _BARS_FOR = 20.0                    # QQQ's call for its bars begins no new try after this
    _SEND_LIMIT = 3.0                   # a message on a channel that is open

    def __init__(self) -> None:
        self._dx = None
        self._current: _Link | None = None
        self._connecting: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()      # the streamer's own, so none is lost while it runs
        self._up = self._worked = False             # connected; and a price has come in since
        # Connections that failed although the login works; the login has its own (session.py).
        self.wait = Wait("DXLink connect")
        # Between connections made only because QQQ needs its bars: 5 s at least, for all readers
        # together, as each one costs everybody a moment without prices.
        self.bars_wait = Wait("DXLink candles", 5.0, least=5.0)
        # Which limit each channel's opening needs, by what it did last: missed one, or opened in
        # good time. All go by the highest, because a server that is slow with one is mostly slow
        # with all; else each would climb the limits by itself, on connections it then drops.
        self._too_slow: dict[str, int] = {}
        # Prices the connections had that QQQ's bars had replaced; until it has its bars.
        self._had: set[tuple[type, str]] = set()
        self._closes = 0                            # teardowns: a call under way ends with one
        self._candle_lock = asyncio.Lock()
        self._pumps: list[asyncio.Task] = []
        self._quotes: dict[str, dict] = {}
        self._trades: dict[str, float] = {}
        # Wall-clock receive time (epoch seconds) of the latest Quote/Trade per symbol,
        # so consumers can enforce a max quote age. Kept across reconnects on purpose:
        # a dropped feed shows up as an ageing timestamp, never as a fresh-looking value.
        self._quote_ts: dict[str, float] = {}
        self._trade_ts: dict[str, float] = {}
        # Previous session close per symbol, from Trade.change (price - change).
        self._prev_close: dict[str, float] = {}
        self._candle_events: asyncio.Queue | None = None
        self._tick_listeners: dict[str, set[TickSubscription]] = {}
        self._runner: asyncio.Task | None = None

    # --- the streamer's own tasks ----------------------------------------
    def _own(self, work: Coroutine, name: str) -> asyncio.Task:
        """Run something to its end, whatever happens to the reader that asked for it."""
        task = asyncio.create_task(work, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.warning("%s failed", task.get_name(), exc_info=exc)

    @staticmethod
    async def _result(task: asyncio.Task) -> bool:
        """Wait beside one of them. Cancelling the waiting reader doesn't touch the task."""
        await asyncio.wait({task})
        return not task.cancelled() and task.exception() is None and bool(task.result())

    # --- connection -----------------------------------------------------
    # The SDK runs its websocket reader + heartbeat in an anyio task group bound to the
    # task that ENTERS its context. If a request handler entered it, a dropped socket
    # raised inside that (long-gone) task's scope: our pumps blocked forever on empty
    # queues, _dx stayed set, every new subscribe failed, and quotes stayed null until
    # a restart. So one dedicated runner task owns the connection for its whole life:
    # when the reader dies, the error surfaces HERE and the connection is dropped, so
    # the next read reconnects.
    _CONNECT_TIMEOUT = 20.0
    _CLOSE_LIMIT = 5.0                  # a dead socket may never finish closing

    async def _connect(self) -> bool:
        session = await get_tt_session()
        if session is None or (isinstance(session, Session) and session.resting()):
            return False                            # no login set up, or none yet: no outage of ours
        ready: asyncio.Future = asyncio.get_running_loop().create_future()
        runner = self._runner = self._own(self._run(session, ready), "tt-dxlink")
        try:
            async with asyncio.timeout(self._CONNECT_TIMEOUT):
                return await asyncio.shield(ready)
        except TimeoutError:
            runner.cancel()
            self._say("DXLink connect timed out")
            self.wait.failed()
            return False
        except asyncio.CancelledError:              # only teardown() cancels a connect
            runner.cancel()
            raise

    async def _run(self, session, ready: asyncio.Future) -> None:
        me = asyncio.current_task()
        try:
            async with DXLinkStreamer(session) as dx:
                self._dx = dx
                self._up, self._worked = True, False
                self._start_pumps()
                ready.set_result(True)
                await asyncio.Event().wait()        # until cancelled or the reader dies
        except asyncio.CancelledError:
            pass                                    # we dropped this connection ourselves
        except NotConnected:
            logger.debug("DXLink: no connection without a login")    # session.py logs and waits
        except BaseException as exc:  # noqa: BLE001 - incl. anyio ExceptionGroups
            if self._runner is not me:
                logger.debug("DXLink: a dropped connection closed with an error", exc_info=True)
            elif ready.done():
                logger.warning("DXLink connection dropped; reconnecting on next read",
                               exc_info=True)
            else:
                self._say("DXLink connect failed", exc)
                self.wait.failed()
        finally:
            if self._runner is me:                  # not already replaced
                self._drop_state()
            if not ready.done():
                ready.set_result(False)

    def _received(self) -> None:
        """A price or a candle came in: only that proves the feed works."""
        self._worked = True
        self.wait.ok()

    def _link(self) -> _Link | None:
        """What belongs to the current connection; None without one."""
        if self._dx is None:
            self._current = None
        elif self._current is None or self._current.dx is not self._dx:
            self._current = _Link(self._dx)
        return self._current

    def _drop_state(self) -> None:
        """Forget the connection. Everything still waiting on it ends now, and what comes next
        starts on a new one with a free lock."""
        if self._up and not self._worked:
            self.wait.failed()                      # up, but it never brought a price
        self._up = False
        link, self._current = self._current, None
        self._dx = None
        self._runner = None
        if link is not None:
            link.over.set()
        for call in list(link.calls) if link else ():
            if call is not asyncio.current_task():
                call.cancel()
        if self._candle_events is not None:
            self._candle_events.put_nowait(None)
        for t in self._pumps:
            if t is not asyncio.current_task():
                t.cancel()
        self._pumps = []
        self._end_tape()

    def _end_tape(self) -> None:
        for listeners in self._tick_listeners.values():
            for listener in listeners:
                listener.invalidate()
        self._tick_listeners.clear()

    def _lose(self, link: _Link, what: str, exc: BaseException | None) -> None:
        """This connection is no good: drop it at once and let it close by itself, so that the
        next reader doesn't wait for that. Nothing happens when it was dropped already."""
        if link is not self._link():
            return
        self._say(what, exc)
        self._drop(link)

    def _drop(self, link: _Link) -> None:
        if link is not self._link():
            return
        runner = self._runner
        self._drop_state()
        if runner is not None:
            runner.cancel()

    def _say(self, what: str, exc: BaseException | None = None) -> None:
        """Why there is no connection: once for an outage (``Wait`` says when it begins to wait
        and when it is over), not once for every try."""
        logger.log(logging.DEBUG if self.wait.failures else logging.WARNING, what, exc_info=exc)

    def _alive(self) -> bool:
        return self._dx is not None and (self._runner is None or not self._runner.done())

    async def _ensure(self) -> bool:
        """A connection, or False. Readers that come while one is being made join it; during
        the wait after failures they get False at once."""
        if self._alive():
            return True
        if self._connecting is None or self._connecting.done():     # done: cancelled before it began
            if self.wait.left() > 0:
                return False
            self._connecting = self._own(self._open(), "DXLink connect")
        await asyncio.wait({self._connecting})
        return self._alive()

    async def _open(self) -> None:
        try:
            await self._connect()
        except Exception as exc:  # noqa: BLE001 - e.g. the login can't be read
            self._say("DXLink connect failed", exc)
            self.wait.failed()
        finally:
            self._connecting = None

    def _call(self, link: _Link, cls, what: str, send: Callable[..., Awaitable]) -> asyncio.Task:
        """Send one message on this connection, after those before it. The task's result is True
        when it went out and the connection is still the current one."""
        async def work() -> bool:
            async with link.locks.setdefault(cls.__name__, asyncio.Lock()):
                if link is not self._link() or not self._usable(link, cls):
                    return False
                name, began = cls.__name__, time.monotonic()
                link.forget_closed()
                opening, missed = name not in link.opened, max(self._too_slow.values(), default=0)
                if not opening:
                    limit = self._SEND_LIMIT
                elif cls is TimeAndSale:
                    limit = self._TAPE_LIMIT
                elif cls is Candle:
                    limit = self._OPEN_LIMITS[missed if around_the_entry() else -1]
                else:
                    limit = self._OPEN_LIMITS[missed]
                    if opening:
                        link.opening.add(asyncio.current_task())
                try:
                    async with asyncio.timeout(limit):
                        used = await send(link.dx)
                except Exception as exc:  # noqa: BLE001 - a dead socket, or no answer in time
                    if opening and isinstance(exc, TimeoutError):
                        last = len(self._OPEN_LIMITS) - 1
                        if cls is Candle:               # starts over after the last
                            self._too_slow[name] = 0 if limit == self._OPEN_LIMITS[last] else missed + 1
                        elif cls is not TimeAndSale:
                            self._too_slow[name] = min(missed + 1, last)
                        if cls in (TimeAndSale, Candle):
                            # Not worth everyone's prices: go on without this channel.
                            logger.warning("DXLink didn't open the %s channel within %.0f s; %s", name, limit,
                                           "the live trade tape is off until the next connection"
                                           if cls is TimeAndSale else "no candles until the next connection")
                            link.dead.add(name)
                            if cls is TimeAndSale:
                                self._end_tape()
                            return False
                    self._lose(link, f"DXLink {what} failed; dropping connection", exc)
                    return False
                finally:
                    link.opening.discard(asyncio.current_task())
                if opening and used is not False:
                    link.opened.add(name)
                    took = time.monotonic() - began
                    if cls is not TimeAndSale:
                        self._too_slow[name] = sum(took * 1.2 > x for x in self._OPEN_LIMITS[:-1])
                    logger.info("DXLink %s channel open after %.2f s", name, took)
                return link is self._link()
        task = self._own(work(), f"DXLink {what}")
        link.calls.add(task)
        task.add_done_callback(link.calls.discard)
        return task

    def _usable(self, link: _Link, cls) -> bool:
        """Whether this connection still has the channel. A channel that didn't open can't be
        asked for again on it: the library would wait without a limit, or, if the server opened
        it late, skip the channel's setup and die of the answer."""
        return cls.__name__ not in link.dead

    async def _subscribe(self, cls, symbol: str) -> bool:
        """Subscribe once per symbol. A failure means the socket is dead: the connection is
        dropped, so the next read reconnects instead of failing forever."""
        link, name = self._link(), cls.__name__
        if link is None:
            return False
        link.forget_closed()
        if symbol in link.subscribed[name]:
            return True
        task = link.joined.get((name, symbol))
        if task is None:
            async def send(dx) -> None:
                await dx.subscribe(cls, [symbol])
                link.subscribed[name].add(symbol)   # of this connection, whichever is current now
            task = link.joined[name, symbol] = self._call(link, cls, f"subscribe {name} {symbol}", send)
            task.add_done_callback(lambda _: link.joined.pop((name, symbol), None))
        return await self._result(task)

    def _start_pumps(self) -> None:
        self._pumps = [
            asyncio.create_task(self._pump(Quote)),
            asyncio.create_task(self._pump(Trade)),
            asyncio.create_task(self._pump(TimeAndSale)),
            asyncio.create_task(self._pump(Candle)),
        ]

    async def _pump(self, cls) -> None:
        link = self._link()
        if link is None:                            # dropped before this pump first ran
            return
        try:
            async for ev in link.dx.listen(cls):
                if cls is not TimeAndSale and not self._worked:
                    self._received()
                if cls is Quote:
                    self._quotes[ev.event_symbol] = {
                        "bid": _num(ev.bid_price), "ask": _num(ev.ask_price),
                        # sizes at the touch (ADR-0010 depth measurement)
                        "bid_size": _num(getattr(ev, "bid_size", None)),
                        "ask_size": _num(getattr(ev, "ask_size", None))}
                    self._quote_ts[ev.event_symbol] = time.time()
                elif cls is Trade:
                    p = _num(ev.price)
                    if p is not None:
                        self._trades[ev.event_symbol] = p
                        self._trade_ts[ev.event_symbol] = time.time()
                        # dxfeed Trade.change is vs the previous session's close.
                        ch = _num(getattr(ev, "change", None))
                        if ch is not None and p - ch > 0:
                            self._prev_close[ev.event_symbol] = round(p - ch, 4)
                elif cls is TimeAndSale:
                    self._publish_sale(ev)
                elif self._candle_events is not None:
                    self._candle_events.put_nowait(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - websocket died; drop so next call reconnects
            self._lose(link, f"DXLink pump ({cls.__name__}) died; will reconnect on demand", exc)

    def _publish_sale(self, ev: TimeAndSale) -> None:
        listeners = self._tick_listeners.get(ev.event_symbol)
        if (not listeners or ev.type != "NEW" or ev.extended_trading_hours
                or ev.time <= 0 or ev.size is None):
            return
        price, size = float(ev.price), float(ev.size)
        if not (math.isfinite(price) and price > 0 and math.isfinite(size) and size > 0):
            return
        tick = {"symbol": ev.event_symbol, "time": ev.time, "price": price,
                "size": size, "updatesPrice": ev.valid_tick}
        # The closing auction belongs to the final regular-session candle.
        # Preserve its exchange timestamp on the tape, including on half days.
        if ev.time % 3_600_000 == 0:
            from app.strategies.iron_fly import calendar
            at = datetime.fromtimestamp(ev.time / 1000, calendar.ET)
            close = calendar.EARLY_CLOSE if calendar.is_early_close(at.date()) else calendar.REGULAR_CLOSE
            if at.time() == close:
                tick["barTime"] = ev.time - 1
        for listener in listeners:
            listener.publish(tick)

    async def _add_tick_listener(self, symbols: list[str], listener: TickSubscription) -> bool:
        if not await self._ensure() or (link := self._link()) is None:
            return False

        async def send(dx) -> bool:
            new = [symbol for symbol in symbols if symbol not in self._tick_listeners]
            for symbol in symbols:
                self._tick_listeners.setdefault(symbol, set()).add(listener)
            if new:
                await dx.subscribe(TimeAndSale, new, refresh_interval=0)
            return bool(new)
        return await self._result(self._call(link, TimeAndSale, "tick subscription", send))

    async def _remove_tick_listener(self, symbols: list[str], listener: TickSubscription):
        link = self._link()
        if link is None:                            # its listeners ended with the connection
            return

        async def send(dx) -> bool:
            unused = []
            for symbol in symbols:
                listeners = self._tick_listeners.get(symbol)
                if listeners and listener in listeners:
                    listeners.remove(listener)
                    if not listeners:
                        unused.append(symbol)
                        del self._tick_listeners[symbol]
            if unused:
                await dx.unsubscribe(TimeAndSale, unused)
            return bool(unused)
        await self._result(self._call(link, TimeAndSale, "tick unsubscribe", send))

    @asynccontextmanager
    async def listen_ticks(self, symbols: list[str]):
        """Subscribe once per symbol across viewers. Feed loss wakes every listener. When only the
        tape didn't open, ``tape_off`` of the listener says until when that lasts."""
        listener = TickSubscription()
        try:
            if not await self._add_tick_listener(symbols, listener):
                link = self._link()
                if link is not None and self._worked and not self._usable(link, TimeAndSale):
                    listener.tape_off = link.over       # only the tape: other prices do come
                listener.invalidate()
            yield listener
        finally:
            with anyio.CancelScope(shield=True):
                await self._remove_tick_listener(symbols, listener)

    async def teardown(self) -> None:
        """Close the connection and stop the streamer's own tasks. It runs to its end, also
        when the caller stops waiting."""
        await asyncio.wait({self._own(self._close(), "DXLink teardown")})

    async def _close(self) -> None:
        self._closes += 1
        me, runner, dx = asyncio.current_task(), self._runner, self._dx
        waiting = [t for t in (self._connecting, runner) if t is not None and not t.done()]
        self._drop_state()
        for t in waiting:
            t.cancel()
        rest = [t for t in {*waiting, *self._tasks} if t is not me and not t.get_name().endswith("teardown")]
        if rest:
            await asyncio.wait(rest, timeout=self._CLOSE_LIMIT)
        if runner is None and dx is not None and hasattr(dx, "__aexit__"):
            try:                                    # context entered outside a runner
                await dx.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    # --- reads ------------------------------------------------------------
    def subscribed(self, symbol: str, quote: bool = True) -> bool:
        """Whether the current connection sends this symbol's trades (and quotes). Sync."""
        link = self._link()
        return link is not None and symbol in link.subscribed["Trade"] and (
            not quote or symbol in link.subscribed["Quote"])

    def prev_close(self, symbol: str) -> float | None:
        """Previous session close (from the latest Trade), or None. Sync cache read."""
        return self._prev_close.get(symbol)

    def cached_quote(self, symbol: str) -> tuple[dict | None, float | None]:
        """Latest cached Quote and its receive time (epoch s), without waiting or
        subscribing. For fast monitor loops; call ``quote()`` once to subscribe."""
        return self._quotes.get(symbol), self._quote_ts.get(symbol)

    def cached_trade(self, symbol: str) -> tuple[float | None, float | None]:
        """Latest cached Trade price and its receive time (epoch s), non-blocking."""
        return self._trades.get(symbol), self._trade_ts.get(symbol)

    async def _wait_for(self, cache: dict, symbol: str, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            v = cache.get(symbol)
            if v is not None:
                return v
            await asyncio.sleep(0.1)
        return cache.get(symbol)

    async def quote(self, symbol: str, timeout: float = 3.0) -> dict | None:
        if not await self._ensure() or not await self._subscribe(Quote, symbol):
            return None
        q = await self._wait_for(self._quotes, symbol, timeout)
        return q if q and (q["bid"] is not None or q["ask"] is not None) else None

    async def trade_price(self, symbol: str, timeout: float = 3.0) -> float | None:
        if not await self._ensure() or not await self._subscribe(Trade, symbol):
            return None
        return await self._wait_for(self._trades, symbol, timeout)

    async def candles(self, symbol: str, interval: str,
                      start: datetime, end: datetime | None = None,
                      idle_seconds: float = 2.0,
                      first_event_timeout: float = 10.0,
                      max_seconds: float = 30.0,
                      replaces: bool | Callable[[], bool] = False) -> list[dict]:
        """One regular-session candle snapshot, oldest first (``_snapshot``).

        When the server doesn't open the candle channel, everybody goes on without candles: the
        connection has other people's prices. With ``replaces`` the reader may have it replaced,
        and asks the new one in the same call: True for QQQ's own bars before its entry
        (``TastytradeSpreadFeed.minute_bars``); a question to ask at that moment for all others
        (``marketdata.replacing``)."""
        how = (symbol, interval, start, end, idle_seconds, first_event_timeout, max_seconds)
        until, closes = time.monotonic() + self._BARS_FOR, self._closes
        bars, link = await self._snapshot(*how)
        while replaces and not bars and link is not None and time.monotonic() < until \
                and closes == self._closes:
            if link is self._link():
                if self._usable(link, Candle):
                    break                           # the channel is fine: there are no bars
                if link.opening and replaces is True:
                    # Quotes may be about to come on this one: replaced now, they start again.
                    await asyncio.wait(set(link.opening))
                    continue
                if self.bars_wait.left() > 0 or not (replaces is True or replaces()):
                    break
                logger.log(logging.DEBUG if self.bars_wait.failures else logging.WARNING,
                           "DXLink: a new connection, because the candle channel didn't open")
                self.bars_wait.failed()
                self._worked = True                 # our choice: not a connection that failed
                self._drop(link)
            elif replaces is not True or self.bars_wait.left() > 0:
                break                               # somebody else's drop: ask again later
            else:
                # Counted too: a server that ends each connection when it is asked for candles
                # would else get one after the other, as fast as they come up.
                self.bars_wait.failed()
            self._had |= {(cls, s) for cls in (Quote, Trade) for s in link.subscribed[cls.__name__]}
            self._own(self._take_over(), "DXLink subscribe again")
            bars, link = await self._snapshot(*how)
        if bars:
            self.bars_wait.ok()
            self._had.clear()
        return bars

    async def _take_over(self) -> None:
        """While QQQ's bars need new connections: ask the new connection for the prices the old one
        had, now and not only at each reader's next look. They need the time the candles take."""
        if await self._ensure():
            await asyncio.gather(*(self._subscribe(cls, symbol) for cls, symbol in sorted(
                self._had, key=lambda x: (x[0].__name__, x[1]))))

    async def _snapshot(self, symbol: str, interval: str, start: datetime, end: datetime | None,
                        idle_seconds: float, first_event_timeout: float,
                        max_seconds: float) -> tuple[list[dict], _Link | None]:
        """Read one candle snapshot; and the connection it was asked on, None without one.

        A completed DXLink snapshot can be returned immediately. For streams without
        snapshot flags, keep collecting until the last matching candle has gone quiet.
        """
        dx_interval = _INTERVALS.get(interval)
        if dx_interval is None:
            return [], None
        lo = int(start.timestamp() * 1000)
        # DXLink canonicalizes "=1d" and "=1m" to "=d" and "=m".
        aliases = {dx_interval, {"1d": "d", "1m": "m"}.get(dx_interval, dx_interval)}
        names = {f"{symbol}{{={alias}{hours}}}" for alias in aliases for hours in ("", ",tho=true")}
        bars = {}
        async with self._candle_lock:
            if not await self._ensure() or (link := self._link()) is None:
                return [], None
            events = asyncio.Queue()
            self._candle_events = events
            try:
                if not await self._result(self._call(
                        link, Candle, f"subscribe candles {symbol} {interval}",
                        lambda dx: dx.subscribe_candle([symbol], dx_interval, start_time=start))):
                    return [], link
                loop = asyncio.get_running_loop()
                stop = loop.time() + max_seconds
                deadline = min(stop, loop.time() + first_event_timeout)
                started = ended = pending = False
                while loop.time() < deadline:
                    try:
                        async with asyncio.timeout_at(deadline):
                            event = await events.get()
                    except TimeoutError:
                        break
                    if event is None:  # connection dropped during the snapshot
                        return [], link
                    if event.event_symbol not in names:
                        continue
                    if getattr(event, "snapshot_begin", False):
                        bars.clear()
                        started, ended = True, False
                    t = int(event.time)
                    if getattr(event, "remove", False):
                        bars.pop(t, None)
                    else:
                        bars[t] = {"symbol": symbol, "time": t, "open": _num(event.open),
                                   "high": _num(event.high), "low": _num(event.low),
                                   "close": _num(event.close), "volume": _num(event.volume) or 0.0}
                    pending = getattr(event, "pending", False)
                    if started:
                        # Time-series snapshots are newest first. Some end with a
                        # boundary record at the requested fromTime instead of END.
                        ended |= (getattr(event, "snapshot_end", False)
                                  or getattr(event, "snapshot_snip", False) or t <= lo)
                        if ended and not pending:
                            break
                    deadline = stop if started or pending else min(stop, loop.time() + idle_seconds)
                if pending or (started and not ended):
                    return [], link
            finally:
                self._candle_events = None
                if link is self._link():            # after the subscribe, even one still under way
                    # Not waited for: a worker that is being stopped must be able to leave.
                    self._call(link, Candle, f"unsubscribe candles {symbol} {interval}",
                               lambda dx: dx.unsubscribe_candle(symbol, dx_interval))
        hi = int((end or datetime.now(timezone.utc)).timestamp() * 1000)
        return [bars[t] for t in sorted(bars) if lo <= t <= hi and (bars[t]["close"] or 0) > 0], link


_streamer: TTStreamer | None = None


def get_streamer() -> TTStreamer:
    global _streamer
    if _streamer is None:
        _streamer = TTStreamer()
    return _streamer
