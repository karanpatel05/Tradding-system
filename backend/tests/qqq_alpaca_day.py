"""A made-up QQQ day against a stand-in Alpaca at the HTTP level.

``StandIn`` answers the app's real requests, behind ``alpaca_recording.Recorder``, so
everything below the strategy runs for real: ``broker.py``, ``orders.py``, ``ledger.py``,
``activities.py``, ``alpaca_client.py``. ``Day`` puts the real runner, one made-up clock and
the stand-in together. All prices are made up. No network, no keys, its own database.
"""
from __future__ import annotations

import asyncio
import itertools
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.broker import ledger, orders
from app.config import get_settings
from app.db import base
from app.strategies.qqq_credit_spread import expiry, logic as L, store
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests.alpaca_recording import Recorder
from tests.test_qqq_spread_runner import DAY, LONG, PLAN, SHORT, FakeFeed, day_bars, run_until

KEY = "qqq_credit_spread"
_CLOSING = {"filled", "canceled", "expired", "rejected"}


class Clock:
    """The day's only clock: sleeping, wherever in the app, moves it."""

    def __init__(self, start: datetime):
        self.t = start

    def now(self, tz=None) -> datetime:
        return self.t.astimezone(tz) if tz else self.t

    def monotonic(self) -> float:
        return self.t.timestamp()

    async def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=max(0.0, float(seconds)))
        await _real_sleep(0)


_real_sleep = asyncio.sleep


def _utc(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class StandIn:
    """Orders, positions and activities, as Alpaca would answer for them.

    ``plan``: what happens to each order sent, in turn (the last entry repeats):
    ``"fill"`` at its limit (0.50 for a market order), ``"rest"`` unfilled, an int for that
    many contracts and then rest, ``"lost"``: it lands and fills but the reply never comes."""

    def __init__(self, clock: Clock, plan=("fill",)):
        self.clock, self.plan = clock, list(plan)
        self.orders: dict[str, dict] = {}
        self.activities: list[dict] = []
        self.shares = 0
        self.gone: set[str] = set()              # expired or assigned contracts
        self.lose_sends = 0                      # the next sends that never arrive
        self._ids = itertools.count(1)
        # The app may take an error for "Alpaca can't be read" and go on: every test checks
        # that the stand-in could answer everything (``Day.done``).
        self.problems: list[str] = []
        self.slow_cancels = 0        # reads for which a cancelled order stays pending_cancel
        self._cancelling: dict[str, int] = {}

    # --- what the test makes happen ---------------------------------------------------
    def _legs(self, o: dict) -> list[dict]:
        return o.get("legs") or [o]

    def fill(self, oid: str, qty: int, prices: dict[str, float]) -> None:
        o = self.orders[oid]
        done = int(o["filled_qty"]) + qty
        status = "filled" if done == int(o["qty"]) else "partially_filled"
        now = _utc(self.clock.now())
        for part in self._legs(o):
            part.update(filled_qty=str(done), filled_avg_price=f"{prices[part['symbol']]:.2f}",
                        status=status, filled_at=now)
            self.activities.append({
                "id": f"fill-{len(self.activities) + 1}", "activity_type": "FILL", "type": "fill",
                "symbol": part["symbol"], "order_id": part["id"], "qty": str(qty),
                "side": "sell_short" if part.get("position_intent") == "sell_to_open"
                else part["side"], "price": part["filled_avg_price"],
                "date": self.clock.now(L.ET).date().isoformat(), "transaction_time": now})
        o.update(filled_qty=str(done), status=status, filled_at=now, updated_at=now)
        if o["symbol"] == "QQQ":
            self.shares += qty if o["side"] == "buy" else -qty
        if o.get("legs"):
            o["filled_avg_price"] = o["limit_price"]

    def users_own(self) -> None:
        """What the user holds beside the app on the same account, with no tag of the app's:
        2 more of the long put, 50 QQQ shares, and a working order to sell one of those puts."""
        now = _utc(self.clock.now())
        for oid, side, qty, filled, status in (("own-bought", "buy", 2, 2, "filled"),
                                               ("own-working", "sell", 1, 0, "new")):
            self.orders[oid] = {
                "id": oid, "client_order_id": f"by-hand-{oid}", "order_class": "simple",
                "symbol": LONG, "side": side, "qty": str(qty), "filled_qty": str(filled),
                "filled_avg_price": "0.40" if filled else None, "limit_price": "0.90",
                "status": status, "submitted_at": now, "created_at": now, "updated_at": now,
                "filled_at": now if filled else None, "asset_class": "us_option", "type": "limit"}
        self.shares += 50

    def liquidate(self, short_px: float, long_px: float, qty: int = 1) -> None:
        """Alpaca's own expiration close of the spread: no order of the app's."""
        oid = f"broker-{next(self._ids)}"
        now = _utc(self.clock.now())
        leg = lambda n, sym, side: {"id": f"{oid}-{n}", "symbol": sym, "side": side, "qty": str(qty),
                                    "filled_qty": "0", "asset_class": "us_option"}
        self.orders[oid] = {
            "id": oid, "client_order_id": oid, "order_class": "mleg", "symbol": "", "side": "",
            "qty": str(qty), "filled_qty": "0", "limit_price": f"{short_px - long_px:.2f}",
            "origin": "broker", "broker_reason": "options_expiration", "submitted_at": now,
            "created_at": now, "legs": [leg("a", SHORT, "buy"), leg("b", LONG, "sell")]}
        self.fill(oid, qty, {SHORT: short_px, LONG: long_px})

    def expire(self, ending: str) -> None:
        """The next morning's records of a put spread: ``worthless``, ``max_loss`` (both legs
        in the money) or ``between`` (the short assigned: 100 shares)."""
        qty = -self._net().get(SHORT, 0)
        day = DAY.isoformat()

        def event(kind, sym, signed):
            self.gone.add(sym)
            self.activities.append({"id": f"{kind}-{sym}", "activity_type": kind, "date": day,
                                    "symbol": sym, "qty": str(signed), "net_amount": "0",
                                    "status": "executed"})

        def stock(sym, kind, shares, strike):
            self.shares += shares
            self.activities.append({"id": f"{kind}-{sym}", "activity_type": "OPTRD", "date": day,
                                    "symbol": "QQQ", "qty": str(shares), "price": str(strike),
                                    "net_amount": str(-shares * strike), "status": "executed"})
        if ending == "worthless":
            event("OPEXP", SHORT, qty)
            event("OPEXP", LONG, -qty)
            return
        event("OPASN", SHORT, qty)
        stock(SHORT, "OPASN", 100 * qty, 650)
        if ending == "max_loss":
            event("OPEXC", LONG, -qty)
            stock(LONG, "OPEXC", -100 * qty, 649)
        else:
            event("OPEXP", LONG, -qty)

    # --- what Alpaca answers ----------------------------------------------------------
    def _net(self) -> dict[str, int]:
        net: dict[str, int] = {}
        for o in self.orders.values():
            for part in self._legs(o):
                n = int(part["filled_qty"]) * (1 if part["side"] == "buy" else -1)
                if part["symbol"] != "QQQ":                      # the shares: self.shares
                    net[part["symbol"]] = net.get(part["symbol"], 0) + n
        return {s: n for s, n in net.items() if n and s not in self.gone}

    def _cancel(self, o: dict, status: str) -> None:
        for part in [o, *(o.get("legs") or [])]:
            part["status"] = status

    def _read(self, orders: list[dict]) -> list[dict]:
        """These orders as one reply shows them; a slow cancel gets one read closer."""
        out = json.loads(json.dumps(orders))
        for o in orders:
            if o["id"] in self._cancelling:
                self._cancelling[o["id"]] -= 1
                if self._cancelling[o["id"]] <= 0:
                    del self._cancelling[o["id"]]
                    self._cancel(o, "canceled")
        return out

    def _positions(self) -> list[dict]:
        net = self._net()
        rows = [{"symbol": s, "qty": str(n), "side": "short" if n < 0 else "long",
                 "avg_entry_price": "0.50", "asset_class": "us_option"} for s, n in net.items()]
        if self.shares:
            rows.append({"symbol": "QQQ", "qty": str(self.shares),
                         "side": "short" if self.shares < 0 else "long",
                         "avg_entry_price": "650", "asset_class": "us_equity"})
        return rows

    def _list(self, params: httpx.QueryParams) -> list[dict]:
        rows = sorted(self.orders.values(), key=lambda o: o["submitted_at"], reverse=True)
        if params["status"] == "open":
            rows = [o for o in rows if o["status"] not in _CLOSING]
        if params.get("symbols"):
            rows = [o for o in rows if params["symbols"] in {p["symbol"] for p in self._legs(o)}]
        for name, keep in (("after", lambda o, t: o > t), ("until", lambda o, t: o < t)):
            if params.get(name):
                at = datetime.fromisoformat(params[name].replace("Z", "+00:00"))
                rows = [o for o in rows if keep(datetime.fromisoformat(
                    o["submitted_at"].replace("Z", "+00:00")), at)]
        return rows[:int(params["limit"])]

    def _post(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if self.orders and self.lose_sends:
            self.lose_sends -= 1
            raise httpx.ConnectTimeout("Alpaca can't be reached", request=req)
        if any(o["client_order_id"] == body["client_order_id"] for o in self.orders.values()):
            return httpx.Response(422, json={"message": "client_order_id must be unique"})
        what = self.plan.pop(0) if len(self.plan) > 1 else self.plan[0]
        oid, now = f"alp-{next(self._ids)}", _utc(self.clock.now())
        o = {**body, "id": oid, "status": "new", "filled_qty": "0", "filled_avg_price": None,
             "submitted_at": now, "created_at": now, "updated_at": now,
             "asset_class": "us_equity" if body.get("symbol") == "QQQ" else "us_option"}
        if body.get("legs"):
            o.update(symbol="", side="", legs=[
                {**leg, "id": f"{oid}-{n}", "qty": body["qty"], "filled_qty": "0", "status": "new",
                 "filled_avg_price": None, "asset_class": "us_option"}
                for n, leg in zip("ab", body["legs"])])
        self.orders[oid] = o
        accepted = json.loads(json.dumps(o))
        n = int(body["qty"]) if what in ("fill", "lost") else 0 if what == "rest" else int(what)
        if n:
            net = abs(float(body["limit_price"])) if body.get("limit_price") else None
            self.fill(oid, n, {SHORT: 0.40 + net, LONG: 0.40} if net is not None
                      else {body["symbol"]: 651.0 if body["symbol"] == "QQQ" else 0.50})
        if what == "lost":
            raise httpx.ReadTimeout("the reply never came", request=req)
        return httpx.Response(200, json=accepted)

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        try:
            return self._answer(req)
        except httpx.TransportError:
            raise
        except Exception as exc:
            self.problems.append(f"{req.method} {req.url}: {exc!r}")
            raise

    def _answer(self, req: httpx.Request) -> httpx.Response:
        path, method, params = req.url.path, req.method, req.url.params
        if method == "POST" and path == "/v2/orders":
            return self._post(req)
        if method == "GET" and path == "/v2/orders":
            return httpx.Response(200, json=self._read(self._list(params)))
        if method == "GET" and path == "/v2/orders:by_client_order_id":
            o = next((o for o in self.orders.values()
                      if o["client_order_id"] == params["client_order_id"]), None)
            return httpx.Response(200, json=o) if o else httpx.Response(404, json={"message": "not found"})
        if path.startswith("/v2/orders/"):
            o = self.orders.get(path.rsplit("/", 1)[-1])
            if o is None:
                return httpx.Response(404, json={"message": "not found"})
            if method == "GET":
                return httpx.Response(200, json=self._read([o])[0])
            if method == "DELETE":
                if o["status"] in _CLOSING:
                    return httpx.Response(422, json={"message": "order is not cancelable"})
                self._cancel(o, "pending_cancel" if self.slow_cancels else "canceled")
                if self.slow_cancels:
                    self._cancelling[o["id"]] = self.slow_cancels
                return httpx.Response(204)
        if method == "GET" and path == "/v2/positions":
            return httpx.Response(200, json=self._positions())
        if method == "GET" and path == "/v2/account/activities":
            kinds = params.get("activity_types")
            return httpx.Response(200, json=[a for a in self.activities
                                             if not kinds or a["activity_type"] in kinds.split(",")])
        raise LookupError("not a request the stand-in knows")


class Day:
    """The real runner on ``DAY`` with a 650/649 put spread, held to expiry."""

    def __init__(self, clock, feed, alpaca, runner, alerts, rec):
        self.clock, self.feed, self.alpaca, self.runner, self.alerts, self.rec = (
            clock, feed, alpaca, runner, alerts, rec)
        self.start = PLAN.entry

    async def until(self, hh: int, mm: int, ss: int = 0) -> None:
        await run_until(self.runner, self.clock, datetime(
            DAY.year, DAY.month, DAY.day, hh, mm, ss, tzinfo=L.ET), max_steps=20000)

    async def session(self) -> dict:
        return await store.get_session(KEY, DAY)

    def check(self, name: str) -> None:
        assert self.alpaca.problems == []
        self.rec.check(name)

    async def next_morning(self) -> None:
        """The five-minute expiry pass at 10:00 ET the next trading day."""
        self.rec.mark("next morning")
        nxt = L.next_session_day(DAY)
        self.clock.t = datetime(nxt.year, nxt.month, nxt.day, 10, 0, tzinfo=L.ET)
        await self.expiry_pass()

    async def expiry_pass(self) -> None:
        await expiry.reconcile_pending_qqq_expiries(now=self.clock.now(timezone.utc))


def _pinned(clock: Clock):
    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now(tz) if tz else clock.now().astimezone().replace(tzinfo=None)
    return Pinned


async def open_day(monkeypatch, tmp_path, *, plan=("fill",), qty=1,
                   hold=True) -> Day:
    from app.db.models import StrategyState
    from app.engine import kill_followup, kill_share_close
    from app.services import strategy_summary
    from app.strategies.qqq_credit_spread import runner as run_mod
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

    clock = Clock(PLAN.entry - timedelta(minutes=2))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/day.db",
                                 connect_args=base.connect_args("sqlite"))
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    await base.init_db()
    async with base.session_scope() as db:
        await db.merge(StrategyState(key=KEY, name="QQQ", status="scanning"))

    s = get_settings()
    for name, value in (("apca_api_key_id", "PK"), ("apca_api_secret_key", "sk"),
                        ("apca_api_base_url", "https://paper-api.alpaca.markets")):
        monkeypatch.setattr(s, name, value)
    if hasattr(s, "enable_live_orders"):
        monkeypatch.setattr(s, "enable_live_orders", True)

    alpaca = StandIn(clock, plan)
    rec = Recorder(alpaca)
    rec.install(monkeypatch)

    # One clock everywhere: sleeping moves it, every "now" reads it.
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(orders, "time", SimpleNamespace(monotonic=clock.monotonic, time=clock.monotonic))
    for module in (ledger, expiry, strategy_summary, kill_share_close):
        monkeypatch.setattr(module, "datetime", _pinned(clock))
    monkeypatch.setattr(run_mod.RealClock, "now", lambda self: clock.now(L.ET))
    from app.routers import dashboard
    monkeypatch.setattr(dashboard, "_now_et", lambda: clock.now(L.ET))

    alerts: list[str] = []

    async def alert(kind, message, data=None):
        alerts.append(message)

    async def log(message, **kw):
        return None
    monkeypatch.setattr("app.services.alerts.send_alert", alert)
    monkeypatch.setattr(kill_followup, "_hooks", lambda: [QqqCreditSpreadStrategy()])
    kill_followup.reset_state()
    expiry._alerted.clear()

    feed = FakeFeed(clock, day_bars())
    feed.quotes = {SHORT: {"bid": 0.80, "ask": 0.84, "mid": 0.82, "bid_size": 40, "ask_size": 25},
                   LONG: {"bid": 0.46, "ask": 0.48, "mid": 0.47, "bid_size": 60, "ask_size": 12}}
    r = run_mod.QqqSpreadRunner(KEY, QqqSpreadParams(max_contracts=qty, hold_to_expiry=hold), feed,
                                AlpacaSpreadBroker(KEY), clock, store=store,
                                alert_fn=alert, log_fn=log)
    return Day(clock, feed, alpaca, r, alerts, rec)
