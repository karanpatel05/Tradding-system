"""Alpaca PAPER execution for the QQQ vertical. Tastytrade is never sent an order.

Every order goes through the app's own transmit path (``broker.orders._transmit``):
armed, keys and host -> durable intent row -> POST with
``client_order_id = tsys-<ref>``. The paper account is shared, so the strategy only
counts what its OWN tagged orders filled (``broker.ledger.app_net_positions``).

Alpaca mleg sign convention (verified by the external runner on this paper account,
2026-11-03): ``limit_price`` NEGATIVE = the least net CREDIT accepted (opening a credit
spread); POSITIVE = the most net DEBIT paid (closing it). A credit sent as a positive
number fills at any price at all.

Re-pricing is cancel-confirmed then resubmit with a fresh tagged id (never PATCH): a
PATCHed replacement is not guaranteed to keep the ``tsys-`` tag, and an untagged fill
would vanish from the app ledger.
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from app.broker import alpaca_client as ac
from app.broker.alpaca_client import AlpacaError

logger = logging.getLogger("trading.qqq_spread.broker")

OPEN_STATUSES = {"new", "accepted", "pending_new", "partially_filled", "held",
                 "accepted_for_bidding", "pending_cancel", "pending_replace", "calculated"}
TERMINAL_UNFILLED = {"canceled", "expired", "rejected", "suspended", "done_for_day"}


def signed_limit(price: float, opening: bool) -> float:
    p = round(abs(float(price)), 2)
    return -p if opening else p


def spread_body(short_occ: str, long_occ: str, qty: int, price: float, opening: bool) -> dict:
    legs = ([{"symbol": short_occ, "ratio_qty": "1", "side": "sell",
              "position_intent": "sell_to_open"},
             {"symbol": long_occ, "ratio_qty": "1", "side": "buy",
              "position_intent": "buy_to_open"}] if opening else
            [{"symbol": short_occ, "ratio_qty": "1", "side": "buy",
              "position_intent": "buy_to_close"},
             {"symbol": long_occ, "ratio_qty": "1", "side": "sell",
              "position_intent": "sell_to_close"}])
    return {"order_class": "mleg", "qty": str(int(qty)), "type": "limit",
            "time_in_force": "day", "limit_price": f"{signed_limit(price, opening):.2f}",
            "legs": legs}


def mark_opening(o: dict, entry_ids=(), entry_coids=()) -> dict:
    """Mark an entry order in an open-orders listing, so a close path never books an
    entry order's fill as a close fill: first by its id (the runner's known entry
    orders - independent of what Alpaca echoes), then by any *_to_open position_intent
    on the order or its legs, if Alpaca returns one."""
    intents = [str(x.get("position_intent") or "") for x in [o, *(o.get("legs") or [])]]
    o["opening"] = (str(o.get("id")) in {str(i) for i in entry_ids}
                    or (o.get("client_order_id") or None) in set(entry_coids)
                    or any(i.endswith("_to_open") for i in intents))
    return o


def order_status(o: dict | None) -> str:
    return str((o or {}).get("status") or "").lower()


def filled_qty(o: dict | None) -> int:
    try:
        return int(round(float((o or {}).get("filled_qty") or 0)))
    except (TypeError, ValueError):
        return 0


def net_fill_price(o: dict | None, opening: bool) -> float | None:
    """Per-share net fill, positive. Alpaca reports a received credit as negative."""
    v = (o or {}).get("filled_avg_price")
    if v in (None, ""):
        return None
    try:
        return abs(float(v))
    except (TypeError, ValueError):
        return None


def leg_fill_prices(o: dict | None) -> dict[str, float]:
    out = {}
    for leg in (o or {}).get("legs") or []:
        sym = ac.occ_unpadded(leg.get("symbol") or "")
        v = leg.get("filled_avg_price")
        if sym and v not in (None, ""):
            try:
                out[sym] = abs(float(v))
            except (TypeError, ValueError):
                pass
    return out


class AlpacaSpreadBroker:
    """The runner's order port. Tests substitute a fake with the same methods."""

    @property
    def name(self) -> str:
        """The account the orders go to, for the journal ("Alpaca paper" / "Alpaca LIVE")."""
        from app.broker import account_mode
        return account_mode.account_label()

    def __init__(self, strategy_key: str) -> None:
        self.key = strategy_key
        from app.engine import entry_block
        self.pause_number = entry_block.number(strategy_key)   # a later Pause ends this worker
        # The day's entry order ids, as the runner knows them (U, the entry record):
        # marked opening in a listing whatever Alpaca's response shape is.
        self.entry_ids: set[str] = set()
        self.entry_coids: set[str] = set()      # tagged client_order_ids of U's refs

    def routing_block(self) -> str | None:
        """Why no order can reach Alpaca paper right now, or None."""
        from app.broker.account_mode import account_label
        if not ac.configured():
            return f"{account_label()} keys are not configured"
        try:
            ac.trading_base()
        except ac.NotArmedError as exc:          # not the live service (ADR-0029)
            return str(exc)
        except ac.PaperLockError as exc:
            return f"paper lock: {exc}"
        return None

    async def submit_spread(self, short_occ: str, long_occ: str, qty: int, price: float,
                            opening: bool, ref: str | None = None) -> dict:
        """``ref``: retry an ``unknown_state`` submit with the SAME order-store ref, so the
        client_order_id is identical and an order that did land is resolved to, not
        duplicated (orders._resolve_duplicate)."""
        from app.broker.orders import _transmit
        from app.engine.order_store import record_intent
        if qty < 1:
            return {"transmitted": False, "detail": "quantity < 1"}
        if (why := self.routing_block()) is not None:
            return {"transmitted": False, "detail": f"blocked: {why}"}
        body = spread_body(short_occ, long_occ, qty, price, opening)
        if ref is None:
            ref = await record_intent(self.key, "QQQ",
                                      "spread_open" if opening else "spread_close", int(qty))
        what = f"QQQ spread {'open' if opening else 'close'} x{qty} @ {body['limit_price']}"
        out = await _transmit(body, ref, what, strategy=self.key, prepared=self.pause_number)
        from app.broker.account_mode import account_label
        logger.warning("[%s] %s -> %s", account_label().upper(), what, out)
        return out

    async def new_ref(self, opening: bool, qty: int) -> str:
        """The order-store ref (its intent row) BEFORE the POST, so the runner can save
        it first: an order that lands while the reply is lost is then always found by
        its client_order_id (P5)."""
        from app.engine.order_store import record_intent
        return await record_intent(self.key, "QQQ", "spread_open" if opening else
                                   "spread_close", int(qty))

    async def order_by_ref(self, ref: str) -> tuple[str, dict | None]:
        """Look an order up by its client_order_id: ("found", order), ("missing", None)
        when Alpaca has none (the POST never landed), or ("error", None)."""
        try:
            o = await ac.request("GET", "/v2/orders:by_client_order_id",
                                 params={"client_order_id": ac.tag(ref), "nested": "true"})
        except AlpacaError as exc:
            if exc.status == 404:
                return "missing", None
            logger.warning("order lookup by ref %s failed: %r", ref, exc)
            return "error", None
        except httpx.HTTPError as exc:
            logger.warning("order lookup by ref %s failed: %r", ref, exc)
            return "error", None
        return ("found", o) if o else ("missing", None)

    async def get_order(self, order_id: str) -> dict | None:
        try:
            return await ac.request("GET", f"/v2/orders/{order_id}",
                                    params={"nested": "true"})
        except (AlpacaError, httpx.HTTPError) as exc:
            logger.warning("order %s read failed: %r", order_id, exc)
            return None

    async def cancel_confirmed(self, order_id: str, wait: float = 6.0,
                               step: float = 0.25) -> dict | None:
        """Cancel and wait until the order is terminal. Returns the final order (which
        may show a fill that landed during the cancel), or None if unreadable."""
        try:
            await ac.request("DELETE", f"/v2/orders/{order_id}", write=True)
        except AlpacaError as exc:
            # 422: already filled/cancelled - the read below tells which.
            logger.info("cancel %s: %s", order_id, exc)
        except httpx.HTTPError as exc:
            logger.warning("cancel %s transport error: %r", order_id, exc)
        except ac.NotArmedError as exc:          # this process may not write: nothing was sent
            logger.error("cancel %s refused: %s", order_id, exc)
        loops = max(1, int(wait / step))
        o = None
        for _ in range(loops):
            o = await self.get_order(order_id)
            if o is not None and order_status(o) not in OPEN_STATUSES:
                return o
            await asyncio.sleep(step)
        return o

    async def leg_quantities(self, short_occ: str, long_occ: str) -> tuple[int, int]:
        """(short qty, long qty) the APP holds in these legs, from its own tagged orders.
        Raises on an unreadable ledger: the caller must not act on a guess."""
        from app.broker.ledger import app_net_positions
        net = await app_net_positions()
        return max(0, -int(net.get(short_occ, 0))), max(0, int(net.get(long_occ, 0)))

    async def closed_by_hand(self, key: str, day, now) -> str:
        """The 16:04 step's check for a spread closed at Alpaca, from the orders that
        ``leg_quantities`` has just read (``hand_closes.check_day``)."""
        from app.strategies.qqq_credit_spread import hand_closes
        return await hand_closes.check_day(key, day, now=now, refresh=False, final=True)

    async def account_leg_quantities(self, short_occ: str, long_occ: str) -> tuple[int, int]:
        """(short qty, long qty) the whole shared paper ACCOUNT holds in these legs
        (GET /v2/positions). Unlike ``leg_quantities`` this sees fills from untagged
        orders placed outside the app, so the runner never tries to close more than
        the account actually holds. Raises on an unreadable account, and on any reply
        that is not a list: an empty 200 must never read as "flat"."""
        rows = await ac.request("GET", "/v2/positions")
        if not isinstance(rows, list):
            raise ValueError(f"/v2/positions returned {type(rows).__name__}, not a list")
        sq = lq = 0
        for p in rows:
            sym = ac.occ_unpadded(p.get("symbol") or "")
            if sym not in (short_occ, long_occ):
                continue
            qty = abs(int(float(p.get("qty") or 0)))
            signed = -qty if (p.get("side") == "short" or float(p.get("qty") or 0) < 0) else qty
            if sym == short_occ:
                sq += signed
            else:
                lq += signed
        return max(0, -sq), max(0, lq)

    async def broker_expiration_fills(self, symbols: set[str]) -> dict[str, dict]:
        """Alpaca's own expiration risk-close fills on these legs (``ledger`` helper):
        {sym: {"qty": signed (buy +), "price", "filled_at", "order_ids"}}. The
        quantities are the whole shared account's: the caller caps them at its own
        position. Raises ValueError when a matched leg has no fill price."""
        from app.broker.ledger import broker_expiration_fills
        return await broker_expiration_fills(set(symbols))

    async def working_orders(self, symbols: set[str]) -> list[dict]:
        """App-owned open orders touching any of these option symbols."""
        from app.broker.ledger import app_open_orders
        orders, _ = await app_open_orders()
        out = []
        for o in orders:
            syms = {ac.occ_unpadded(l.get("symbol") or "") for l in o.get("legs") or []}
            syms.add(ac.occ_unpadded(o.get("symbol") or ""))
            if syms & symbols:
                out.append(mark_opening(o, getattr(self, "entry_ids", ()),
                                        getattr(self, "entry_coids", ())))
        return out
