"""Alpaca ``trade_updates`` stream in SHADOW mode (ADR-0014 rollout step 2): log only.

One websocket to Alpaca paper's trade stream, opened by the trader process only. It
records the app's own order events and measures how much sooner they arrive than the
REST polls that drive trading today. It drives nothing: no strategy reads it, no order
is placed, cancelled or booked from it, and the order-history cache and ledger stay
REST-authoritative.

* **Paper lock:** the URL is derived only from ``alpaca_client.trading_base()``, so a
  non-paper base (or observer mode) refuses to connect, exactly as REST writes refuse.
* **Trader only, live orders only:** started inside ``_trader_services()``; each connect
  attempt needs ``TRADE_STREAM_SHADOW`` on (off by default), ENABLE_LIVE_ORDERS on and
  keys set. Cancelled before the trader lock is released.
* **Only the app's events:** ``tsys-`` client ids, plus Alpaca's own broker-origin
  orders (the #52 expiration liquidations) on a contract the app holds. The held set is
  seeded from the ledger (``app_net_positions``) at every connect and reconnect and
  refreshed every minute, so a liquidation of a position opened before a restart is
  kept, plus every contract the app's own events traded. A broker-origin event on any
  other contract is dropped but logged (``TRADE_STREAM_DROPPED``: contract, event,
  status only), so a filtered app liquidation would show; other tools' own orders are
  only counted. Account identifiers are never logged.
* **Volume:** fills, partial fills and final statuses log at INFO, routine statuses
  (new, accepted, pending_*) at DEBUG; final orders are pruned from memory after an hour.
* **Per order, the latest snapshot by rank:** status rank (new < partially filled <
  final), then filled_qty, then event time; a duplicate or out-of-order event never
  moves an order backwards.
* **What it logs:** one ``TRADE_STREAM {json}`` line per kept event: Alpaca's event
  time to local receipt, status, filled qty and, for multi-leg orders, whether the
  payload carries every leg with its filled_qty. ``latency.on_stream_event`` records
  when the stream first saw an order final beside when a REST read did, in
  ``GET /api/orders/latency``.
* **Down is normal, not an error loop:** reconnects with backoff (1 s doubling to
  30 s); a refusal or unexpected close is logged with Alpaca's own text (so a
  connection-limit refusal is visible) and one alert is sent after a sustained outage.

Alpaca documents no connection limit for this stream (its market-data stream allows 1),
so the app assumes one: only the trader connects, and this module never opens the
market-data stream.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, Callable

from app.broker import alpaca_client as ac

logger = logging.getLogger("trading.broker.trade_stream")

PATH = "/stream"
BACKOFF_START = 1.0
BACKOFF_MAX = 30.0
OUTAGE_ALERT_SECONDS = 300.0
HANDSHAKE_TIMEOUT = 10.0
PING_INTERVAL = 20.0
IDLE_CHECK_SECONDS = 30.0         # retry cadence while routing is off or keys are missing
FINAL = {"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced"}
PRUNE_AFTER_SECONDS = 3600.0
HELD_REFRESH_SECONDS = 60.0        # re-read the app's held contracts while connected
PRUNE_ABOVE = 200                  # orders kept before final ones are pruned
_RANK = {"new": 0, "accepted": 0, "pending_new": 0, "accepted_for_bidding": 0,
         "pending_replace": 1, "pending_cancel": 1, "stopped": 1, "held": 1, "suspended": 1,
         "calculated": 1, "partially_filled": 2}
_LOG_FIELDS = ("id", "client_order_id", "symbol", "order_class", "side", "type", "status",
               "qty", "filled_qty", "filled_avg_price", "limit_price", "submitted_at",
               "filled_at", "canceled_at", "origin")


class StreamRefused(Exception):
    """Alpaca answered the handshake with something other than an authorized listen."""


def stream_url() -> str:
    """wss URL of the trade stream on the mode-locked trading base. Raises
    PaperLockError / TraderLockError exactly as a REST write would."""
    base = ac.trading_base()        # the account mode's host (paper-api / api.alpaca.markets)
    return "wss://" + base.split("://", 1)[1] + PATH


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _ts(v) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def rank(order: dict, event_ts: float | None) -> tuple:
    status = str(order.get("status") or "")
    return (3 if status in FINAL else _RANK.get(status, 0), _num(order.get("filled_qty")),
            event_ts or 0.0)


def mleg_check(order: dict) -> dict | None:
    """For a multi-leg order: does the payload carry every leg with its filled_qty, and
    do the legs' fills match the parent's (filled_qty x ratio)? None for other orders."""
    if order.get("order_class") != "mleg":
        return None
    legs = order.get("legs")
    if not isinstance(legs, list) or not legs:
        return {"complete": False, "missing": ["legs"]}
    missing = sorted({k for leg in legs for k in ("symbol", "side", "filled_qty", "ratio_qty")
                      if not isinstance(leg, dict) or leg.get(k) in (None, "")})
    parent = _num(order.get("filled_qty"))
    consistent = all(abs(_num(leg.get("filled_qty")) - parent * (_num(leg.get("ratio_qty")) or 1))
                     < 1e-9 for leg in legs if isinstance(leg, dict))
    return {"complete": not missing, "missing": missing, "legs": len(legs),
            "fills_consistent": consistent}


def _symbols(order: dict) -> set[str]:
    legs = order.get("legs") if isinstance(order.get("legs"), list) else []
    return {ac.occ_unpadded(str(o.get("symbol") or "")) for o in [order, *legs]
            if isinstance(o, dict) and o.get("symbol")}


def _redact(text: str) -> str:
    return text if len(text) <= 300 else text[:300] + "..."


class TradeStream:
    """The shadow listener. ``connect`` is ``websockets.connect`` (or a test fake)."""

    def __init__(self, connect: Callable | None = None, *, wall: Callable[[], float] = time.time,
                 sleep: Callable = asyncio.sleep, held: Callable | None = None):
        self._connect = connect
        self._held_fn = held or _ledger_held
        self._wall = wall
        self._sleep = sleep
        self.snapshots: dict[str, dict] = {}        # order id -> {"order", "rank", "event"}
        self.connected = False
        self.connected_at: float | None = None
        self.down_since: float | None = None
        self.alerted = False
        self.events = 0
        self.dropped = 0
        self.reconnects = 0
        self.last_event_at: float | None = None
        self.last_error: str | None = None
        self.app_symbols: set[str] = set()          # contracts the app's own orders traded
        self.held: set[str] = set()                 # the app's open contracts (ledger)
        self.held_at: float | None = None

    # --- events --------------------------------------------------------------------
    def on_frame(self, raw: Any) -> None:
        """One websocket frame (text or binary JSON; one message or a list)."""
        try:
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            msg = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Trade stream: unreadable frame (%d bytes) ignored", len(raw or b""))
            return
        for m in msg if isinstance(msg, list) else [msg]:
            if isinstance(m, dict) and m.get("stream") == "trade_updates":
                self.on_event(m.get("data") or {})

    def on_event(self, data: dict) -> None:
        order = data.get("order") if isinstance(data, dict) else None
        if not isinstance(order, dict) or not order.get("id"):
            return
        if ac.is_app_owned(order.get("client_order_id")):
            self.app_symbols |= _symbols(order)
        elif order.get("origin") == "broker":
            if not _symbols(order) & (self.app_symbols | self.held):
                self.dropped += 1      # a liquidation on a contract the app doesn't hold
                logger.info("TRADE_STREAM_DROPPED %s", json.dumps(
                    {"event": data.get("event"), "origin": "broker",
                     "symbols": sorted(_symbols(order)), "status": order.get("status")},
                    separators=(",", ":")))
                return
        else:
            self.dropped += 1          # another tool's own order: counted, not logged
            return
        recv = self._wall()
        event_ts = _ts(data.get("timestamp"))
        r = rank(order, event_ts)
        oid = str(order["id"])
        prev = self.snapshots.get(oid)
        newer = prev is None or r >= prev["rank"]
        if newer:
            self.snapshots[oid] = {"order": order, "rank": r, "event": data.get("event"),
                                   "recv": recv}
            self._prune(recv)
        self.events += 1
        self.last_event_at = recv
        line = {"event": data.get("event"), "regressed": not newer,
                "event_to_recv_ms": round((recv - event_ts) * 1000.0, 1) if event_ts else None,
                **{k: order.get(k) for k in _LOG_FIELDS if order.get(k) is not None}}
        if data.get("qty") is not None:
            line["exec_qty"], line["exec_price"] = data.get("qty"), data.get("price")
        if (check := mleg_check(order)) is not None:
            line["mleg"] = check
        routine = r[0] < 2 and data.get("event") not in ("fill", "partial_fill")
        logger.log(logging.DEBUG if routine else logging.INFO, "TRADE_STREAM %s",
                   json.dumps(line, separators=(",", ":"), default=str))
        if newer:
            from app.broker import latency
            latency.on_stream_event(order, recv)

    def _prune(self, now: float) -> None:
        if len(self.snapshots) <= PRUNE_ABOVE:
            return
        for oid in [o for o, s in self.snapshots.items()
                    if s["rank"][0] == 3 and now - s["recv"] > PRUNE_AFTER_SECONDS]:
            del self.snapshots[oid]

    async def refresh_held(self) -> None:
        """Re-read the app's held contracts from the ledger. A failed read keeps the
        last set (a stale extra contract is harmless; a missing one would drop a #52
        liquidation event)."""
        try:
            self.held = set(await self._held_fn())
            self.held_at = self._wall()
        except Exception as exc:  # noqa: BLE001 - the listener never fails on this
            logger.warning("Trade stream: held contracts not refreshed (%s: %s)",
                           type(exc).__name__, _redact(str(exc)))

    async def _refresh_held_loop(self) -> None:
        while True:
            await asyncio.sleep(HELD_REFRESH_SECONDS)
            await self.refresh_held()

    def snapshot(self, order_id: str) -> dict | None:
        snap = self.snapshots.get(str(order_id))
        return dict(snap["order"]) if snap else None

    def status(self) -> dict:
        return {"connected": self.connected, "connected_at": self.connected_at,
                "down_since": self.down_since, "events": self.events,
                "dropped_other": self.dropped, "reconnects": self.reconnects,
                "last_event_at": self.last_event_at, "last_error": self.last_error,
                "orders": len(self.snapshots), "held": len(self.held),
                "held_at": self.held_at}

    # --- connection ------------------------------------------------------------------
    async def _handshake(self, ws) -> None:
        s = ac.headers()
        await ws.send(json.dumps({"action": "auth", "key": s["APCA-API-KEY-ID"],
                                  "secret": s["APCA-API-SECRET-KEY"]}))
        auth = await asyncio.wait_for(ws.recv(), HANDSHAKE_TIMEOUT)
        if not _is(auth, "authorization", lambda d: d.get("status") == "authorized"):
            raise StreamRefused(f"auth: {_text(auth)}")
        await ws.send(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
        ack = await asyncio.wait_for(ws.recv(), HANDSHAKE_TIMEOUT)
        if not _is(ack, "listening", lambda d: "trade_updates" in (d.get("streams") or [])):
            raise StreamRefused(f"listen: {_text(ack)}")

    def _ready(self) -> bool:
        from app.config import get_settings
        from app.engine import order_arming
        s = get_settings()
        return bool(s.enable_live_orders and s.trade_stream_shadow and ac.configured()
                    and order_arming.is_armed())

    async def run(self) -> None:
        """Connect, listen and log until cancelled. Never raises except on cancel."""
        if self._connect is None:
            import websockets
            self._connect = websockets.connect
        backoff = BACKOFF_START
        while True:
            if not self._ready():
                await self._sleep(IDLE_CHECK_SECONDS)
                continue
            try:
                url = stream_url()
            except ac.PaperLockError as exc:
                logger.error("Trade stream refused to connect: %s", exc)
                return
            try:
                async with self._connect(url, ping_interval=PING_INTERVAL,
                                         ping_timeout=PING_INTERVAL,
                                         open_timeout=HANDSHAKE_TIMEOUT) as ws:
                    await self._handshake(ws)
                    self.connected, self.connected_at = True, self._wall()
                    if self.down_since is not None:
                        logger.warning("Trade stream reconnected after %.0f s down",
                                       self.connected_at - self.down_since)
                    else:
                        logger.info("Trade stream connected (shadow mode, log only)")
                    self.down_since, self.alerted, backoff = None, False, BACKOFF_START
                    await self.refresh_held()          # every connect and reconnect
                    refresher = asyncio.create_task(self._refresh_held_loop())
                    try:
                        async for raw in ws:
                            self.on_frame(raw)
                    finally:
                        # Fully stopped before a reconnect (no leaked 60 s ledger readers)
                        # or the lifespan's shutdown. asyncio.wait never raises the
                        # child's CancelledError but still lets a cancel of THIS task
                        # through (a suppress() here would swallow it and hang shutdown).
                        refresher.cancel()
                        await asyncio.wait({refresher})
                    raise ConnectionError("stream closed by Alpaca")
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as exc:  # noqa: BLE001 - down is a state, never a crash
                self.last_error = _redact(f"{type(exc).__name__}: {exc}")
                logger.warning("Trade stream down (%s); retrying in %.0f s",
                               self.last_error, backoff)
            self.connected = False
            self.reconnects += 1
            now = self._wall()
            self.down_since = self.down_since or now
            if not self.alerted and now - self.down_since >= OUTAGE_ALERT_SECONDS:
                self.alerted = True
                await _alert(f"Alpaca trade stream down for {now - self.down_since:.0f} s "
                             f"(shadow mode: trading is unaffected): {self.last_error}")
            await self._sleep(backoff)
            backoff = min(BACKOFF_MAX, backoff * 2)


async def _ledger_held() -> set[str]:
    """The app's open contracts (unpadded OCC / stock symbols) from its own ledger (the
    #101 order-history cache keeps this cheap)."""
    from app.broker.ledger import app_net_positions
    return set(await app_net_positions())


def _parse(raw) -> list:
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        msg = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return []
    return msg if isinstance(msg, list) else [msg]


def _is(raw, stream: str, ok: Callable[[dict], bool]) -> bool:
    return any(isinstance(m, dict) and m.get("stream") == stream
               and isinstance(m.get("data"), dict) and ok(m["data"]) for m in _parse(raw))


def _text(raw) -> str:
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    return _redact(text)


async def _alert(message: str) -> None:
    try:
        from app.services.alerts import send_alert
        await send_alert("trade_stream_down", message)
    except Exception:  # noqa: BLE001 - an alert never breaks the listener
        logger.exception("Trade stream outage alert failed")


_stream: TradeStream | None = None


def current() -> TradeStream | None:
    return _stream


async def run_shadow() -> None:
    """The trader's background task (main._trader_services)."""
    global _stream
    _stream = TradeStream()
    await _stream.run()
