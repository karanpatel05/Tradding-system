"""A made-up day with both QQQ spreads: two real runners, range-edge's real gate, one stand-in
Alpaca at the HTTP level, one database and one clock. All prices are made up.

The clock moves only when both runners are waiting, and then wakes one of them at a time (main
first), so a day runs the same way every time. Every request to Alpaca is noted with the
strategy that sent it: ``requests("main")`` of a day with range-edge must equal those of the
same day without it."""
from __future__ import annotations

import asyncio
import contextvars
import json
import re
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace

import httpx

from app.broker import ledger
from app.strategies.qqq_credit_spread import expiry, logic as L, store
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests import qqq_alpaca_day
from tests.qqq_alpaca_day import DAY, PLAN, Clock, StandIn, _real_sleep, open_day
from tests.test_qqq_spread_runner import LONG, SHORT, FakeFeed, day_bars

MAIN, EDGE = "qqq_credit_spread", "qqq_range_edge"
E_SHORT, E_LONG = L.occ_symbol(DAY, "P", 648.0), L.occ_symbol(DAY, "P", 647.0)
LEGS = {MAIN: (SHORT, LONG), EDGE: (E_SHORT, E_LONG)}
WHO = {"main": MAIN, "edge": EDGE}
_who: contextvars.ContextVar[str | None] = contextvars.ContextVar("whose_task", default=None)
STUCK = 30.0                          # real seconds without any progress


class SharedClock(Clock):
    def __init__(self, start: datetime):
        super().__init__(start)
        self.tasks: dict[str, asyncio.Task] = {}
        self.waiting: dict[str, tuple[datetime, asyncio.Future]] = {}

    async def sleep(self, seconds: float) -> None:
        who = _who.get()
        if who is None:                                 # the test itself
            await _real_sleep(0)
            return
        assert who not in self.waiting, f"{who} sleeps twice at once"
        done = asyncio.get_running_loop().create_future()
        self.waiting[who] = self.t + timedelta(seconds=max(0.0, float(seconds))), done
        try:
            await done
        finally:
            self.waiting.pop(who, None)

    def start(self, who: str, coro) -> None:
        def run():
            _who.set(who)
            return asyncio.ensure_future(coro)
        self.tasks[who] = contextvars.copy_context().run(run)

    async def _settle(self) -> list[str]:
        """Wait until every running strategy is waiting for the clock."""
        since = monotonic()
        while True:
            live = [w for w, t in self.tasks.items() if not t.done()]
            for t in self.tasks.values():
                if t.done() and not t.cancelled() and t.exception():
                    raise t.exception()
            if all(w in self.waiting for w in live):
                return live
            assert monotonic() - since < STUCK, f"stuck at {self.now(L.ET):%H:%M:%S}: {live}, {list(self.waiting)}"
            await _real_sleep(0)

    async def until(self, t: datetime) -> None:
        while True:
            live = await self._settle()
            due = [(self.waiting[w][0], w != "main", w) for w in live]
            if not due or min(due)[0] > t:
                break
            at, _, who = min(due)
            self.t = max(self.t, at)
            self.waiting.pop(who)[1].set_result(None)
            await _real_sleep(0)
        self.t = max(self.t, t)


class Both(StandIn):
    """``plans``: what happens to each strategy's orders, in turn, as in ``StandIn.plan``."""

    def __init__(self, clock, plans):
        super().__init__(clock)
        self.plans = {who: list(p) for who, p in plans.items()}
        self.power = lambda: 10_000.0
        self.seen: list[tuple] = []
        self.then: list[tuple] = []          # with each: the newest order, the oldest unfinished one
        self.refuse: dict[str, list[httpx.Response]] = {"main": [], "edge": []}

    def fill(self, oid, qty, prices):
        legs = self._legs(self.orders[oid])
        if len(legs) == 2 and legs[0]["symbol"] not in prices:
            prices = dict(zip([x["symbol"] for x in legs], prices.values()))
        super().fill(oid, qty, prices)

    def _post(self, req):
        who = "edge" if EDGE in json.loads(req.content)["client_order_id"] else "main"
        if self.refuse[who]:
            return self.refuse[who].pop(0)
        self.plan = self.plans[who]
        return super()._post(req)

    def _answer(self, req):
        self.seen.append((_who.get(), self.clock.now(L.ET).strftime("%m-%d %H:%M:%S.%f")[:-4], req.method,
                          req.url.path, dict(req.url.params), json.loads(req.content) if req.content else None))
        at = {o["id"]: datetime.fromisoformat(o["submitted_at"].replace("Z", "+00:00")) for o in self.orders.values()}
        live = [at[o["id"]] for o in self.orders.values() if o["status"] not in qqq_alpaca_day._CLOSING]
        self.then.append((max(at.values(), default=None), min(live, default=None)))
        if (req.method, req.url.path) == ("GET", "/v2/account"):
            return httpx.Response(200, json={"options_buying_power": str(self.power())})
        return super()._answer(req)

    def ours(self, who: str) -> list[dict]:
        return [o for o in self.orders.values() if WHO[who] in o["client_order_id"]]

    def expire_spread(self, who: str, ending: str) -> None:
        names = qqq_alpaca_day.SHORT, qqq_alpaca_day.LONG
        qqq_alpaca_day.SHORT, qqq_alpaca_day.LONG = LEGS[WHO[who]]
        before = len(self.activities)
        try:
            self.expire(ending)
        finally:
            qqq_alpaca_day.SHORT, qqq_alpaca_day.LONG = names
        for a in self.activities[before:]:
            if a["activity_type"] == "OPTRD":
                a["price"] = str(int(a["id"][-8:]) / 1000)
                a["net_amount"] = str(-int(a["qty"]) * float(a["price"]))


class TwoDay:
    def __init__(self, clock, alpaca, alerts, runners, paused, facts):
        self.clock, self.alpaca, self.alerts, self.runners, self.paused, self.facts = (
            clock, alpaca, alerts, runners, paused, facts)

    def start(self, *who: str) -> None:
        for w in who or self.runners:
            self.clock.start(w, self.runners[w]().run_forever())
            self.facts.running.add(w)

    async def until(self, hh, mm, ss=0) -> None:
        await self.clock.until(datetime(DAY.year, DAY.month, DAY.day, hh, mm, ss, tzinfo=L.ET))

    async def stop(self, *who: str) -> None:
        """As a restart ends it: cancelled wherever it is."""
        for w in who or list(self.clock.tasks):
            task = self.clock.tasks.pop(w, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.facts.running.discard(w)

    async def row(self, who: str) -> dict | None:
        return await store.get_session(WHO[who], DAY)

    async def status(self) -> dict[str, str | None]:
        return {w: (r or {}).get("status") for w in WHO if (r := await self.row(w)) or True}

    async def next_morning(self) -> None:
        nxt = L.next_session_day(DAY)
        self.clock.t = datetime(nxt.year, nxt.month, nxt.day, 10, 0, tzinfo=L.ET)
        await expiry.reconcile_pending_qqq_expiries(now=self.clock.now(timezone.utc))

    def requests(self, who: str) -> list[tuple]:
        """What it sent and when, order ids numbered by its own orders.

        One value is left out: where the order history starts (``after``). The app keeps one
        history for the whole account and asks from its newest known order on, so an order of
        the other strategy moves that by seconds, or lets one full read be a short one.
        ``check_history_starts`` says whether it is still early enough."""
        ids: dict[str, str] = {}

        def plain(x):
            text = re.sub(r"(tsys-[\w-]+-)[0-9a-f]{8}", r"\1ref", json.dumps(x, sort_keys=True))
            return re.sub(r"alp-\d+", lambda m: ids.setdefault(m[0], f"<{len(ids) + 1}>"), text)
        return [tuple(plain({k: v for k, v in x.items() if k != "after"} if x is params and self._history(path, params)
                            else x) for x in (at, method, path, params, body))
                for w, at, method, path, params, body in self.alpaca.seen if w == who]

    @staticmethod
    def _history(path: str, params: dict) -> bool:
        """The account's whole order history, not the orders on one symbol."""
        return path == "/v2/orders" and params.get("status") == "all" and "symbols" not in params

    def check_history_starts(self) -> int:
        """Each read of the history starts almost a day before the newest order, and before
        every order that could still change then: nothing can be missed. Returns how many."""
        n = 0
        for (_, at, _, path, params, _), (newest, live) in zip(self.alpaca.seen, self.alpaca.then):
            if self._history(path, params) and "after" in params:
                start, n = datetime.fromisoformat(params["after"]), n + 1
                for must in (newest, live):
                    assert must is None or start <= must - timedelta(hours=23), (at, params["after"], must)
        return n


async def two_day(monkeypatch, tmp_path, *, main=("fill",), edge=("fill",), who=("main", "edge"),
                  size=1, last_entry="15:00", first_price=648.40) -> TwoDay:
    """``who``: the strategies that are switched on. ``last_entry``: earlier than the app's, for
    a day that waits until then. ``first_price``: QQQ at 9:30; the hour ends at 650.60, so
    main sells the 650 put and range-edge's own rule the first price less 0.05, rounded down."""
    from app.db import base
    from app.db.models import StrategyState
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner
    from app.strategies.qqq_range_edge import gate as G
    clock = SharedClock(PLAN.entry - timedelta(minutes=2))
    alpaca = Both(clock, {"main": main, "edge": edge})
    monkeypatch.setattr(qqq_alpaca_day, "Clock", lambda _start: clock)
    monkeypatch.setattr(qqq_alpaca_day, "StandIn", lambda *_a: alpaca)
    day = await open_day(monkeypatch, tmp_path)
    ledger.reset_history_cache()                 # each day starts as a new process would
    monkeypatch.setattr(G, "time", SimpleNamespace(monotonic=clock.monotonic))
    async with base.session_scope() as db:
        await db.merge(StrategyState(key=EDGE, name="QQQ edge", status="scanning"))
    paused: set[str] = set()
    bars, step = day_bars(), (650.60 - first_price) / 59
    for i, b in enumerate(bars[:60]):
        px = first_price + step * max(0, i - 1)
        nxt = first_price + step * i
        b.update(open=px, close=nxt, low=min(px, nxt) - .05, high=max(px, nxt) + .05)

    class Facts(G.Facts):
        running: set[str] = set()
        limit = (True, 2 * size)

        def main_running(self):
            return "main" in self.running

        async def main_paused(self):
            return "main" in paused

        async def both_limit(self):
            return self.limit
    facts = Facts()
    facts.running = set()

    def runner(w: str):
        async def is_paused():
            return w in paused

        async def alert(kind, message, data=None):
            day.alerts.append(message)

        async def log(message, **kw):
            return None
        feed = FakeFeed(clock, bars)
        s, l = LEGS[WHO[w]]
        feed.quotes = {s: {"bid": 0.80, "ask": 0.84, "mid": 0.82, "bid_size": 40, "ask_size": 25},
                       l: {"bid": 0.46, "ask": 0.48, "mid": 0.47, "bid_size": 60, "ask_size": 12}} if w == "main" else {
                       s: {"bid": 0.24, "ask": 0.27, "mid": 0.255, "bid_size": 40, "ask_size": 25},
                       l: {"bid": 0.12, "ask": 0.14, "mid": 0.13, "bid_size": 60, "ask_size": 12}}
        p = QqqSpreadParams(max_contracts=size, hold_to_expiry=True, entry_deadline=last_entry)
        more = {}
        if w == "edge":
            from dataclasses import replace
            p = replace(p, hold_seconds=2 * p.hold_seconds, poll_steps=tuple(2 * x for x in p.poll_steps))
            more = {"gate": G.RangeEdgeGate(clock, facts, grace_minutes=p.grace_minutes), "name": "QQQ edge"}
        r = QqqSpreadRunner(WHO[w], p, feed, AlpacaSpreadBroker(WHO[w]), clock, store=store, alert_fn=alert,
                            log_fn=log, entries_paused_fn=is_paused, **more)
        r._cap_key = MAIN                       # its size here is the test's, not a saved cap
        two.feeds[w] = feed
        return r
    two = TwoDay(clock, alpaca, day.alerts, {w: (lambda w=w: runner(w)) for w in who}, paused, facts)
    two.feeds = {}
    return two
