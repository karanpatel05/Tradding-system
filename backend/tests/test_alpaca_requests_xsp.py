"""Every request the XSP iron fly sends to Alpaca on made-up days, compared with saved
files (the format, and how to save them: tests/alpaca_recording.py).

What runs is the app's own: the worker loop, the runner on the settings' defaults, the
executor, the port, the order layer, the ledger and the kill switch. Made up: Alpaca (an
HTTP stand-in on tests/fly_fakes.py's FakeAlpaca), the quotes and the clock. The day's
fund snapshot (one GET /v2/account by a separate task) is not part of these days.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from time import monotonic

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.broker import activities, ledger
from app.broker import orders as ord_mod
from app.config import Settings, get_settings
from app.db import base
from app.strategies.iron_fly import store
from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor, AlpacaPort
from app.strategies.iron_fly.params import IronFlyParams
from app.strategies.iron_fly.runner import IronFlyRunner
from tests.alpaca_recording import Recorder, pin, pin_order_layer
from tests.fly_fakes import FakeAlpaca, occ_for
from tests.test_fly_recenter import _bodies_of, steps
from tests.test_iron_fly_sim import FakeFeed, SimClock, at, flat, ramp
from tests.test_xsp_fly_sim import D, KEY
from tests.test_xsp_settlement_trueup import _rows

NEXT = D + timedelta(days=1)
# conftest scripts this away in XSP test files; here the real reader must run.
_REAL_ACTIVITIES = activities.account_activities
# These days send orders (to the stand-in), so the test process is armed (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")
_OPEN = ("new", "partially_filled")
REAL_LIMIT = 60.0           # real seconds a stretch of a day may take (they take 1 to 5)


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch, tmp_path):
    """Each day has its own empty database. Kill re-checks every open trade record it
    finds, so one left by another test would change what it reads at Alpaca."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/day.db",
                                 connect_args=base.connect_args("sqlite"))
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    await base.init_db()
    yield
    await engine.dispose()


class AlpacaServer(FakeAlpaca):
    """The fake Alpaca behind HTTP. ``at_mid``: a combo order fills at once (the market
    makers improve the price). ``may_fill(order)``: False keeps an order resting.
    ``lose``: the POSTs (1 = the first) that land but whose reply never arrives;
    ``lag``: how many lookups by client id then still say 404."""

    def __init__(self, feed) -> None:
        super().__init__(feed)
        self.posts = 0
        self.at_mid = False
        self.may_fill = lambda o: True
        self.lose: set[int] = set()
        self.lag = 0
        self.activities: list[dict] = []

    def _try_fill(self, o):
        if not self.may_fill(o):
            return
        body = o["body"]
        if self.at_mid and body.get("order_class") == "mleg":
            o["body"] = {**body, "limit_price": "-0.01"}
        super()._try_fill(o)
        o["body"] = body

    def _full(self, o: dict) -> dict:
        return {**self._view(o), "submitted_at": o["submitted_at"], "asset_class": "us_option",
                "order_class": o["body"].get("order_class") or "simple"}

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        path, q = req.url.path, req.url.params
        gone = httpx.Response(404, json={"message": "order not found"})
        if (req.method, path) == ("POST", "/v2/orders"):
            body = json.loads(req.content)
            self.posts += 1
            out = await self.submit(body, "", int(body["qty"]))
            if not out["transmitted"]:
                return httpx.Response(422, json={"message": out["detail"]})
            o = self.orders[out["order_id"]]
            o["client_order_id"] = body["client_order_id"]
            o["submitted_at"] = self.feed.clock.now().astimezone(timezone.utc).isoformat()
            if self.posts in self.lose:
                raise httpx.ReadTimeout("the reply was lost", request=req)
            return httpx.Response(200, json=self._full(o))
        if (req.method, path) == ("GET", "/v2/orders"):
            rows = [self._full(o) for o in self.orders.values()
                    if q["status"] == "all" or o["status"] in _OPEN]
            for name, keep in (("after", lambda a, b: a > b), ("until", lambda a, b: a < b)):
                if name in q:
                    rows = [r for r in rows if keep(datetime.fromisoformat(r["submitted_at"]),
                                                    datetime.fromisoformat(q[name]))]
            return httpx.Response(200, json=rows[::-1][:int(q["limit"])])
        if (req.method, path) == ("GET", "/v2/orders:by_client_order_id"):
            if self.lag:
                self.lag -= 1
                return gone
            o = next((o for o in self.orders.values()
                      if o["client_order_id"] == q["client_order_id"]), None)
            return httpx.Response(200, json=self._full(o)) if o else gone
        if path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[-1]
            if oid not in self.orders:
                return gone
            if req.method == "DELETE":
                if self.orders[oid]["status"] not in _OPEN:
                    return httpx.Response(422, json={"message": "order is not cancelable"})
                await self.cancel(oid)
                return httpx.Response(204)
            if req.method == "GET":
                await self.get_order(oid)
                return httpx.Response(200, json=self._full(self.orders[oid]))
        if (req.method, path) == ("GET", "/v2/positions"):
            return httpx.Response(200, json=[
                {"symbol": s, "qty": str(n), "side": "long" if n > 0 else "short",
                 "avg_entry_price": "1", "asset_class": "us_option"}
                for s, n in sorted((await self.positions()).items())])
        if (req.method, path) == ("GET", "/v2/account/activities"):
            return httpx.Response(200, json=[
                r for r in self.activities
                if r["activity_type"] in q["activity_types"].split(",")])
        raise AssertionError(f"the stand-in Alpaca has no {req.method} {path}")


class Day:
    """One made-up XSP day on the app's own code. ``to(t)`` runs the worker until ``t``
    and parks it there."""

    def __init__(self, monkeypatch, path) -> None:
        self.clock = clock = SimClock(at(D, 9, 0))
        self.feed = feed = FakeFeed(clock, path)
        self.alpaca = AlpacaServer(feed)
        self.rec = Recorder(self.alpaca)
        self.rec.install(monkeypatch)
        self.task = None
        s = get_settings()
        for k, v in (("apca_api_key_id", "PK"), ("apca_api_secret_key", "sk"),
                     ("apca_api_base_url", "https://paper-api.alpaca.markets"),
                     ("enable_live_orders", True)):
            monkeypatch.setattr(s, k, v)
        monkeypatch.setattr(activities, "account_activities", _REAL_ACTIVITIES)
        ledger.reset_history_cache()

        def advance(seconds):
            clock.t += timedelta(seconds=seconds)
        pin_order_layer(monkeypatch, clock.now, advance)
        pin(monkeypatch, (ledger, "_now", clock.now))      # else: the day's legs expired

        async def quote(occ):
            sym = next(m for m, (r, k, e) in feed.meta.items()
                       if occ_for(e, r, k).replace(" ", "") == occ)
            q = feed.quote(sym)
            return q.bid, q.ask
        monkeypatch.setattr(ord_mod, "_index_option_quote", quote)

        async def equity():
            return 5000.0
        params = IronFlyParams.for_xsp(Settings(_env_file=None))
        assert params.mode == "alpaca_paper" and params.broker_stops
        self.runner = IronFlyRunner(KEY, params, feed,
                                    AlpacaFlyExecutor(AlpacaPort(KEY), feed, clock), clock,
                                    equity_fn=equity)

    async def to(self, t) -> dict:
        self.clock.hold_at(t)
        if self.task is None:
            self.task = asyncio.ensure_future(self.runner.run_forever())
        give_up = monotonic() + REAL_LIMIT
        while self.clock.now() < t:
            assert not self.task.done(), "the worker ended early"
            assert monotonic() < give_up, (
                f"the made-up day is stuck at {self.clock.now():%H:%M:%S} on its way to "
                f"{t:%H:%M:%S}, after {REAL_LIMIT:g} s of real time")
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)            # let its last step finish: it is parked now
        return await store.get_session(KEY, D)

    async def end(self) -> None:
        self.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await self.task

    async def stop(self) -> None:
        """After a day that failed half-way: its worker must not run on into the next test."""
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.wait([self.task], timeout=REAL_LIMIT)


def _status(s: dict) -> dict:
    return {l["role"]: l["status"] for l in s["legs"]}


# --- the days ------------------------------------------------------------------------
async def entry(day: Day) -> None:
    """Filled at the first try; the broker-side stops go on."""
    day.alpaca.at_mid = True
    s = await day.to(at(D, 9, 50))
    assert s["status"] == "open" and len(day.alpaca.orders) == 3        # the combo, two stops
    await day.end()


async def repriced(day: Day) -> None:
    """The first tries don't fill: the price walks down until one does."""
    s = await day.to(at(D, 9, 50))
    combos = [b for b in day.alpaca.bodies if b.get("order_class") == "mleg"]
    assert s["status"] == "open" and len({b["limit_price"] for b in combos}) >= 3
    await day.end()


async def recentered(day: Day) -> None:
    """The index moves a point before a fill: the fly moves to the new strikes."""
    day.alpaca.may_fill = lambda o: (o["body"].get("order_class") != "mleg"
                                     or _bodies_of(o["body"]) == 599.0)
    s = await day.to(at(D, 9, 50))
    assert s["status"] == "open" and s["body_strike"] == 599.0
    assert len(s["reconciliation"]["recenters"]) == 1
    await day.end()


def _broker_stops_never_fire(day: Day) -> None:
    day.alpaca.stops_never_trigger = True


async def one_stop(day: Day) -> None:
    """Alpaca's stop never fires, so the app cancels it and closes the leg itself."""
    _broker_stops_never_fire(day)
    s = await day.to(at(D, 11, 30))
    assert _status(s)["short_call"] == "stopped" and _status(s)["short_put"] == "open"
    await day.end()


async def two_stops(day: Day) -> None:
    """Both sides are stopped by the app, one after the other."""
    _broker_stops_never_fire(day)
    s = await day.to(at(D, 13, 30))
    assert _status(s)["short_call"] == _status(s)["short_put"] == "stopped"
    await day.end()


async def broker_stop(day: Day) -> None:
    """Alpaca's own stop order fills; the app sends no close."""
    s = await day.to(at(D, 11, 30))
    call = next(l for l in s["legs"] if l["role"] == "short_call")
    assert call["status"] == "stopped" and call["broker_stop"]["status"] == "filled"
    assert not [b for b in day.alpaca.bodies if b.get("position_intent") == "buy_to_close"
                and b["type"] != "stop_limit"]
    await day.end()


async def settled(day: Day) -> None:
    """Held to the cash settlement; the next morning's true-up to Alpaca's own value."""
    day.alpaca.day_expire_at = at(D, 16, 0)
    s = await day.to(at(D, 20, 0))
    assert s["status"] == "settled" and s["settlement_price"] == pytest.approx(602.3)
    day.alpaca.activities = _rows(s, 602.28)
    day.rec.mark("next morning")
    s = await day.to(at(NEXT, 8, 5))
    assert s["reconciliation"]["settlement"]["status"] == "adjusted"
    await day.end()


async def lost_reply(day: Day) -> None:
    """The entry order and the first stop land, but Alpaca's replies never arrive: each is
    found again by its client id, never sent twice."""
    day.alpaca.at_mid, day.alpaca.lose, day.alpaca.lag = True, {1, 2}, 1
    s = await day.to(at(D, 9, 50))
    assert s["status"] == "open" and len(day.alpaca.orders) == 3
    assert {l["broker_stop"]["status"] for l in s["legs"] if l["action"] == "SELL"} == {"working"}
    await day.end()


async def kill(day: Day) -> None:
    """The kill switch with the fly open and both stops resting at Alpaca."""
    from app.engine.manager import engine_manager
    from app.routers.dashboard import kill_switch
    day.alpaca.at_mid = True
    await day.to(at(D, 10, 59))
    for right, strike in (("C", 610), ("P", 590)):
        # Still bid, so Kill sells them (unbid wings are left to settle).
        day.feed.overrides[day.feed.sym(D, right, strike)] = lambda t: (0.10, 0.14)
    await day.to(at(D, 11, 0))
    day.rec.mark("kill switch")
    engine_manager._tasks[KEY] = day.task
    out = await kill_switch()
    assert out["flatten"]["ok"], out
    assert await day.alpaca.positions() == {}


DAYS = {
    "xsp_entry": (entry, flat(600.2)),
    "xsp_repriced": (repriced, flat(600.2)),
    "xsp_recentered": (recentered, steps((at(D, 9, 45, 5), 598.9))),
    "xsp_one_stop": (one_stop, ramp(at(D, 11, 0), at(D, 11, 20), 600.0, 603.5)),
    "xsp_two_stops": (two_stops, None),
    "xsp_broker_stop": (broker_stop, ramp(at(D, 11, 0), at(D, 11, 20), 600.0, 603.5)),
    "xsp_settled": (settled, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 602.3)),
    "xsp_lost_reply": (lost_reply, flat(600.2)),
    "xsp_kill": (kill, flat(600.2)),
}


def _up_then_down(t):
    """Up to the call's stop by 11:20, then down through the put's by 13:20."""
    up = ramp(at(D, 11, 0), at(D, 11, 20), 600.0, 603.5)
    down = ramp(at(D, 12, 0), at(D, 13, 20), 603.5, 595.0)
    return up(t) if t < at(D, 12, 0) else down(t)


async def record(monkeypatch, name: str) -> Recorder:
    run, path = DAYS[name]
    day = Day(monkeypatch, path or _up_then_down)
    day.rec.lanes(monkeypatch, ord_mod, "_close_guarded_leg")     # Kill closes legs side by side
    try:
        await run(day)
    finally:
        await day.stop()
    return day.rec


@pytest.mark.asyncio
@pytest.mark.parametrize("name", DAYS)
async def test_the_requests_to_alpaca_are_the_saved_ones(monkeypatch, name):
    (await record(monkeypatch, name)).check(name)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,path,body", [
    ("xsp_entry", "/v2/orders", {"time_in_force": "gtc"}),
    ("xsp_kill", "/v2/orders", {"qty": 1})])                  # a number instead of "1"
async def test_one_changed_body_field_is_caught(monkeypatch, name, path, body):
    from app.broker import alpaca_client as ac
    monkeypatch.delenv("RECORD_ALPACA_REQUESTS", raising=False)
    real = ac.request

    async def request(method, p, **kw):
        if method == "POST" and p == path:
            kw["json"] = {**kw["json"], **body}
        return await real(method, p, **kw)
    monkeypatch.setattr(ac, "request", request)
    with pytest.raises(AssertionError, match="the requests to Alpaca changed at line"):
        (await record(monkeypatch, name)).check(name)
