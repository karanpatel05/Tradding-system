"""Alpaca PAPER executor for the XSP iron fly: real orders, real fills.

Every order goes through the app's own Alpaca path (``broker.orders._transmit``):
ENABLE_LIVE_ORDERS gate -> paper lock -> durable intent row -> POST with
``client_order_id = tsys-<ref>``. The paper account is shared, so only the app's own
tagged orders count (``broker.ledger``). Tastytrade is never sent an order.

Index options do not accept IOC/FOK, so every order is a DAY limit that is polled for
``window`` seconds and then cancelled (cancel confirmed, final state re-read: a fill can
land during the cancel). The result carries Alpaca's own per-leg average fill prices;
nothing is assumed. ``order_intents`` is not used for fill state (its status is never
advanced); the order is always read back from Alpaca.

Sign convention for mleg limits (verified on this paper account, see
``qqq_credit_spread/broker.py``): NEGATIVE limit_price = the least net credit accepted.
"""
from __future__ import annotations

import asyncio

import logging

import httpx

from app.broker import alpaca_client as ac
from app.broker.alpaca_client import AlpacaError
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly.executor import OrderResult

logger = logging.getLogger("trading.iron_fly.alpaca")

# Terminal order states. Anything else (including stopped, suspended, pending_cancel,
# an unexpected value or an empty status) counts as still working: treated as open, so
# a stuck order becomes "unknown" and the strategy holds further orders for review.
TERMINAL = frozenset({"filled", "canceled", "expired", "rejected", "done_for_day",
                      "replaced"})
def option_tick(price: float, underlying: str = "") -> float:
    """XSP: $0.01 under $3.00, $0.05 from $3.00 (index option increments). Any other
    underlying: pennies."""
    if underlying.strip().upper() == "XSP":
        return 0.01 if price < 3.0 - 1e-9 else 0.05
    return 0.01


def _f(v) -> float | None:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def status_of(o: dict | None) -> str:
    return str((o or {}).get("status") or "").lower()


def filled_qty(o: dict | None) -> int:
    return int(round(_f((o or {}).get("filled_qty")) or 0))


class AlpacaPort:
    """Thin port over the app's Alpaca path. Tests substitute a fake with these methods."""

    def __init__(self, strategy_key: str) -> None:
        self.key = strategy_key

    def routing_block(self) -> str | None:
        from app.config import get_settings
        from app.broker.account_mode import account_label
        if not get_settings().enable_live_orders:
            return f"order routing is off (ENABLE_LIVE_ORDERS): nothing would reach {account_label()}"
        if not ac.configured():
            return f"{account_label()} keys are not configured"
        try:
            ac.trading_base()
        except ac.NotArmedError as exc:          # not the live service (ADR-0029)
            return str(exc)
        except ac.PaperLockError as exc:
            return f"paper lock: {exc}"
        return None

    async def submit(self, body: dict, intent: str, qty: int) -> dict:
        """Send an order the executor described, through the app's shared order path:
        mleg -> ``orders.submit_combo_order`` (per-leg intents from the app ledger,
        signed limit), single leg -> ``orders.submit_option_order``. Both apply the routing gate and paper lock,
        record an intent, and attach the tsys- tag.

        The fly's entry combo (intent ``fly_open``, every leg ``*_to_open``) is sent with
        ``position_intent="open"`` (ADR-0010 step 4b): when the account holds none of the
        legs (one /v2/positions read) the order layer skips its full order-history ledger
        scan before each POST. Anything else, and any combo with a leg not marked to
        open, keeps the full check; single legs (closes, stops, unwinds) are unchanged."""
        from app.broker import orders
        if (why := self.routing_block()) is not None:
            return {"transmitted": False, "detail": f"blocked: {why}"}
        expected_root = self.key.split("_", 1)[0].upper()
        deadline = None
        from app.strategies.iron_fly import store
        if self.key in store.FLY_KEYS:
            first = (body.get("legs") or [body])[0]
            contract = orders.parse_occ(first.get("symbol") or "")
            session = await store.get_session(self.key, contract[1]) if contract else None
            deadline = session.get("close_time") if session else None
            if deadline is None:
                return {"transmitted": False,
                        "detail": f"{expected_root} session cutoff unavailable"}
        if body.get("order_class") == "mleg":
            legs, root = [], None
            for x in body["legs"]:
                parsed = orders.parse_occ(x["symbol"])
                if parsed is None:
                    return {"transmitted": False, "detail": f"bad OCC {x['symbol']}"}
                root, exp, right, strike = parsed
                if root != expected_root:
                    return {"transmitted": False, "detail": f"{self.key} cannot route {root} options"}
                legs.append({"expiry": exp, "strike": strike, "right": right,
                             "action": "SELL" if x["side"] == "sell" else "BUY"})
            limit = float(body["limit_price"])
            opening = intent == "fly_open" and all(
                str(x.get("position_intent") or "").endswith("_to_open") for x in body["legs"])
            out = await orders.submit_combo_order(
                root, legs, net_price=abs(limit), action="SELL" if limit < 0 else "BUY",
                reason=f"{self.key} {intent}", quantity=int(qty), strategy_key=self.key,
                submit_before=deadline, position_intent="open" if opening else None)
        else:
            parsed = orders.parse_occ(body["symbol"])
            if parsed is None or parsed[0] != expected_root:
                return {"transmitted": False, "detail": f"unexpected OCC {body['symbol']} for {self.key}"}
            out = await orders.submit_option_order(
                body["symbol"], body["side"], int(qty),
                limit_price=float(body["limit_price"]) if "limit_price" in body else None,
                position_intent=body["position_intent"], strategy_key=self.key,
                reason=intent, submit_before=deadline,
                order_type=body.get("type", "limit"),
                stop_price=float(body["stop_price"]) if "stop_price" in body else None)
        if out.get("paper"):        # the gate turned off between checks: nothing was sent
            out = {**out, "transmitted": False}
        return out

    async def find_by_ref(self, ref: str) -> tuple[str, dict | None]:
        """("found", order) | ("missing", None) for a 404 | ("error", None) when the
        lookup itself failed (which proves nothing about the order)."""
        try:
            o = await ac.request("GET", "/v2/orders:by_client_order_id",
                                 params={"client_order_id": ac.tag(ref)})
        except AlpacaError as exc:
            return ("missing", None) if exc.status == 404 else ("error", None)
        except httpx.HTTPError:
            return "error", None
        return ("found", o) if o and o.get("id") else ("missing", None)

    async def get_order(self, order_id: str) -> dict | None:
        try:
            return await ac.request("GET", f"/v2/orders/{order_id}", params={"nested": "true"})
        except (AlpacaError, httpx.HTTPError) as exc:
            logger.warning("order %s read failed: %r", order_id, exc)
            return None

    async def cancel(self, order_id: str) -> None:
        """Ask Alpaca to cancel. A 429 (rate limit) is retried with backoff: it is a refused
        request, never an order outcome; the caller still re-reads the order until it is
        terminal before sending anything else."""
        for wait in (0.5, 1.0, 2.0, None):
            try:
                await ac.request("DELETE", f"/v2/orders/{order_id}", write=True)
                return
            except AlpacaError as exc:
                if exc.status == 429 and wait is not None:
                    logger.warning("cancel %s rate-limited (429); retrying in %.1fs",
                                   order_id, wait)
                    await asyncio.sleep(wait)
                    continue
                logger.info("cancel %s: %s", order_id, exc)   # 422: already filled/cancelled
                return
            except httpx.HTTPError as exc:
                logger.warning("cancel %s transport error: %r", order_id, exc)
                return
            except ac.PaperLockError as exc:     # this process may not write: nothing was sent
                logger.error("cancel %s refused: %s", order_id, exc)
                return

    async def positions(self, *, include_expired: bool = False) -> dict[str, int]:
        """App-owned net qty per OCC symbol (raises on an unreadable ledger)."""
        from app.broker.ledger import app_net_positions
        return await app_net_positions(include_expired=include_expired)

    async def open_orders(self) -> list[dict]:
        """App-owned parent orders that are not terminal (by ``TERMINAL``, so
        pending_cancel / stopped / suspended count as working). Raises on a read error."""
        from app.broker.ledger import app_orders
        return [o for o in await app_orders("all") if status_of(o) not in TERMINAL]

    async def orders_on(self, symbol: str, *, open_only: bool) -> list[dict]:
        """App-owned single-leg orders on one OCC symbol: open only (Alpaca status=open,
        a short list, polled), or all of them with their fills (full app history; read
        only when a position check finds an unbooked fill). Filtered here by symbol, not
        with Alpaca's ``symbols`` parameter. Raises on a read error."""
        from app.broker.ledger import app_orders
        rows = await app_orders("open" if open_only else "all")
        rows = [o for o in rows if ac.occ_unpadded(o.get("symbol") or "") == symbol]
        return [o for o in rows if status_of(o) not in TERMINAL] if open_only else rows


def occ(leg: dict) -> str:
    return ac.occ_unpadded(leg.get("occ") or leg["symbol"])


class AlpacaFlyExecutor:
    name = "alpaca_paper"
    supports_combo = True

    def __init__(self, port, feed, clock, *, window: float = 4.0, step: float = 0.5,
                 cancel_wait: float = 6.0, lookup_wait: float = 4.0) -> None:
        self.port, self.feed, self.clock = port, feed, clock
        self.window, self.step, self.cancel_wait = window, step, cancel_wait
        self.lookup_wait = lookup_wait
        self._working: set[str] = set()

    # --- helpers -------------------------------------------------------------
    def _mids(self, legs: list[dict], max_age: float | None) -> dict[str, float] | str:
        """Feed mids for slippage logging, and the freshness guard: never send an order
        decided on a stale quote."""
        out = {}
        for leg in legs:
            q = self.feed.quote(leg["symbol"])
            if q is None or not L.quote_valid(q.bid, q.ask):
                return f"no quote for {leg['symbol']}"
            if max_age is not None:
                age = q.age(self.clock.now())
                if age is None or age > max_age:
                    return f"stale quote for {leg['symbol']} (age {age}s > {max_age:g}s)"
            out[leg["role"]] = L.mid(q.bid, q.ask)
        return out

    async def _submit(self, body: dict, intent: str,
                      qty: int) -> tuple[str | None, str, bool]:
        """(order_id, why_not, unknown). ``unknown`` = the order may exist at Alpaca but
        couldn't be identified: the caller must fail closed (never resend)."""
        oid, why, unknown, _ref = await self._submit_ref(body, intent, qty)
        return oid, why, unknown

    async def _submit_ref(self, body: dict, intent: str, qty: int, *,
                          lookup_wait: float | None = None
                          ) -> tuple[str | None, str, bool, str]:
        """``_submit`` plus the order's client ref, so an unknown order can be looked up
        again later. ``lookup_wait`` overrides how long an unknown POST is looked up
        here (0 = one immediate lookup)."""
        out = await self.port.submit(body, intent, qty)
        ref = str(out.get("ref") or "")
        if out.get("transmitted") and out.get("order_id"):
            return str(out["order_id"]), "", False, ref
        if out.get("unknown_state") or out.get("transmitted"):   # landed, id unknown
            if not ref:
                return None, f"order state unknown, no ref: {out.get('detail')}", True, ""
            # The POST may have landed: look it up by its tagged id for a few seconds.
            # A 404 may just be lag; a failed lookup proves nothing. Either way, if it
            # stays unresolved the state is unknown, never "rejected".
            wait = self.lookup_wait if lookup_wait is None else lookup_wait
            deadline = self.clock.now().timestamp() + wait
            last = "lookup not attempted"
            while True:
                kind, o = await self.port.find_by_ref(ref)
                if kind == "found" and o:
                    return str(o["id"]), "", False, ref
                last = "not found" if kind == "missing" else "lookup failed"
                if self.clock.now().timestamp() >= deadline:
                    break
                await self.clock.sleep(self.step)
            why = "transmitted without an order id" if out.get("transmitted") else \
                "order state unknown after POST"
            return None, f"{why} ({last}; ref {ref})", True, ref
        return None, str(out.get("detail") or "not transmitted"), False, ref

    # --- resting orders: place / wait / finish (the mid-priced repricing loops) ---------
    RATE_LIMIT_HINTS = ("rate limit", "too many requests", "429")

    async def place(self, body: dict, intent: str, qty: int, *,
                    resolve_seconds: float = 30.0) -> OrderResult:
        """POST one order and leave it working (no window, no cancel).

        ``placed`` (order_id) | ``rejected`` | ``rate_limited`` (a 429: a refused request,
        never an order outcome; back off and keep going) | ``not_placed`` | ``unknown``.
        An ambiguous POST (5xx, timeout, no id: it may have landed) is resolved by its
        client id before anything else is sent: found -> ``placed`` (adopted); still not
        found after ``resolve_seconds`` -> ``not_placed`` (safe to send again); lookups
        that keep failing -> ``unknown`` (the caller halts; the halt sweeps the legs)."""
        out = await self.port.submit(body, intent, qty)
        ref = str(out.get("ref") or "")
        if out.get("transmitted") and out.get("order_id"):
            oid = str(out["order_id"])
            self._working.add(oid)
            return OrderResult("placed", detail=f"placed {oid}", order_id=oid)
        if out.get("unknown_state") or out.get("transmitted"):
            if not ref:
                return OrderResult("unknown", detail=f"order state unknown, no ref: "
                                                     f"{out.get('detail')}")
            deadline = self.clock.now().timestamp() + resolve_seconds
            last = None
            while True:
                kind, o = await self.port.find_by_ref(ref)
                if kind == "found" and o and o.get("id"):
                    oid = str(o["id"])
                    self._working.add(oid)
                    return OrderResult("placed", detail=f"adopted {oid} (ref {ref})",
                                       order_id=oid)
                last = kind
                if self.clock.now().timestamp() >= deadline:
                    break
                await self.clock.sleep(max(self.step, 1.0))
            # Only a final "missing" proves it never landed: an earlier miss followed by
            # failed lookups could be an order that became visible late (never double it).
            if last == "missing":
                return OrderResult("not_placed", detail=f"ref {ref} not found at Alpaca "
                                                        f"after {resolve_seconds:g}s")
            return OrderResult("unknown", detail=f"order state unknown (ref {ref}): "
                                                 "lookups failed")
        detail = str(out.get("detail") or "not transmitted")
        # orders._transmit_order reports the HTTP status of a refusal; the text hints are
        # only a fallback for a path that doesn't.
        if out.get("http_status") == 429 or (
                out.get("http_status") is None
                and any(h in detail.lower() for h in self.RATE_LIMIT_HINTS)):
            return OrderResult("rate_limited", detail=detail)
        return OrderResult("rejected", detail=detail)

    async def wait(self, order_id: str, window: float) -> dict | None:
        """Read a working order until it is terminal or ``window`` seconds pass; never
        cancels. A failed read (incl. a 429) just reads again."""
        deadline = self.clock.now().timestamp() + window
        o = None
        while True:
            o = await self.port.get_order(order_id) or o
            if o is not None and status_of(o) in TERMINAL:
                self._working.discard(order_id)
                return o
            if self.clock.now().timestamp() >= deadline:
                return o
            await self.clock.sleep(self.step)

    async def finish(self, order_id: str) -> dict | None:
        """Cancel a working order and re-read it until terminal (a fill can land during
        the cancel). None or non-terminal = state unknown: the caller must not resend."""
        o = await self._cancel_confirmed(order_id)
        if o is not None and status_of(o) in TERMINAL:
            self._working.discard(order_id)
        return o

    @staticmethod
    def combo_body(legs: list[dict], qty: int, limit_credit: float) -> dict:
        return {"order_class": "mleg", "qty": str(int(qty)), "type": "limit",
                "time_in_force": "day",
                "limit_price": f"{-round(abs(limit_credit), 2):.2f}",   # negative = credit
                "legs": [{"symbol": occ(l), "ratio_qty": "1",
                          "side": "sell" if l["action"] == "SELL" else "buy",
                          "position_intent": ("sell_to_open" if l["action"] == "SELL"
                                              else "buy_to_open")} for l in legs]}

    @staticmethod
    def single_body(leg: dict, side: str, qty: int, limit: float) -> tuple[dict, str]:
        opening = side == leg["action"]
        intent = f"{'buy' if side == 'BUY' else 'sell'}_to_{'open' if opening else 'close'}"
        return ({"symbol": occ(leg), "qty": str(int(qty)), "side": side.lower(),
                 "type": "limit", "time_in_force": "day", "limit_price": f"{limit:.2f}",
                 "position_intent": intent}, intent)

    @staticmethod
    def combo_result(o: dict | None, legs: list[dict], qty: int, mids: dict, oid: str,
                     limit: float) -> OrderResult:
        """The final state of a finished (terminal) combo."""
        if o is None or status_of(o) not in TERMINAL:
            return OrderResult("unknown", filled_qty=filled_qty(o) if o else 0,
                               detail=f"combo {oid} "
                                      f"{'unreadable' if o is None else 'still ' + status_of(o)}"
                                      "; not sending another order")
        n = filled_qty(o)
        by_sym = {ac.occ_unpadded(x.get("symbol") or ""): x for x in o.get("legs") or []}
        prices = {}
        for l in legs:
            px = _f((by_sym.get(occ(l)) or {}).get("filled_avg_price"))
            if px is not None:
                prices[l["role"]] = abs(px)
        if n and len(prices) < len(legs):
            return OrderResult("unknown", filled_qty=n,
                               detail=f"combo {oid} filled {n} but leg prices missing: "
                                      f"{sorted(prices)}; reconcile")
        status = "filled" if n >= qty else ("partial" if n else "unfilled")
        return OrderResult(status, n, prices, mids,
                           f"alpaca combo {oid} {status_of(o)} {n}/{qty} at limit "
                           f"{-abs(limit):.2f}", order_id=oid)

    @staticmethod
    def single_result(o: dict | None, leg: dict, qty: int, mids: dict, oid: str,
                      limit: float) -> OrderResult:
        if o is None or status_of(o) not in TERMINAL:
            return OrderResult("unknown", filled_qty=filled_qty(o) if o else 0,
                               detail=f"order {oid} "
                                      f"{'unreadable' if o is None else 'still ' + status_of(o)}"
                                      "; not sending another order")
        n = filled_qty(o)
        fill = _f(o.get("filled_avg_price"))
        if n and fill is None:
            return OrderResult("unknown", filled_qty=n,
                               detail=f"order {oid} filled {n} without a price; reconcile")
        status = "filled" if n >= qty else ("partial" if n else "unfilled")
        return OrderResult(status, n, {leg["role"]: abs(fill)} if n else {}, mids,
                           f"alpaca {oid} {status_of(o)} {n}/{qty} @ "
                           f"{fill if fill is not None else '-'} (limit {limit:.2f})",
                           order_id=oid)

    async def _settle_order(self, order_id: str, window: float | None = None) -> dict | None:
        """Poll until terminal or the window ends (``window`` overrides the default),
        then cancel and re-read the final state (a fill can land during the cancel)."""
        self._working.add(order_id)
        deadline = self.clock.now().timestamp() + (self.window if window is None else window)
        o = None
        while True:
            o = await self.port.get_order(order_id) or o
            if o is not None and status_of(o) in TERMINAL:
                break
            if self.clock.now().timestamp() >= deadline:
                o = await self._cancel_confirmed(order_id) or o
                break
            await self.clock.sleep(self.step)
        if o is not None and status_of(o) in TERMINAL:
            self._working.discard(order_id)
        return o

    async def _cancel_confirmed(self, order_id: str) -> dict | None:
        await self.port.cancel(order_id)
        o = None
        for _ in range(max(1, int(self.cancel_wait / self.step))):
            o = await self.port.get_order(order_id) or o
            if o is not None and status_of(o) in TERMINAL:
                return o
            await self.clock.sleep(self.step)
        logger.error("Iron fly order %s still open after cancel", order_id)
        return o

    # --- executor protocol -----------------------------------------------------
    async def combo(self, legs: list[dict], qty: int, limit_credit: float, *,
                    max_age: float | None = None,
                    window: float | None = None) -> OrderResult:
        """One 4-leg net-credit mleg DAY limit. It rests ``window`` seconds (default: the
        executor's), then is cancelled and re-read until terminal, so the caller never
        has two combos working."""
        mids = self._mids(legs, max_age)
        if isinstance(mids, str):
            return OrderResult("unfilled", detail=mids)
        if limit_credit <= 0:
            return OrderResult("rejected", detail=f"non-positive credit limit {limit_credit}")
        # Multi-leg limits are sent in pennies for XSP by design (no $0.05 rounding
        # for XSP above $3): Alpaca paper accepted and filled a real XSP 4-leg combo at a
        # penny limit on 2026-11-25 ("combo fill 1/1 at limit credit 5.87", after 5.94).
        # Rounding a credit to a nickel would only give up credit.
        body = {"order_class": "mleg", "qty": str(int(qty)), "type": "limit",
                "time_in_force": "day",
                "limit_price": f"{-round(abs(limit_credit), 2):.2f}",   # negative = credit
                "legs": [{"symbol": occ(l), "ratio_qty": "1",
                          "side": "sell" if l["action"] == "SELL" else "buy",
                          "position_intent": ("sell_to_open" if l["action"] == "SELL"
                                              else "buy_to_open")} for l in legs]}
        oid, why, unknown = await self._submit(body, "fly_open", qty)
        if oid is None:
            return OrderResult("unknown" if unknown else "rejected",
                               detail=f"combo not placed: {why}")
        o = await self._settle_order(oid, window)
        if o is None:
            return OrderResult("unknown", detail=f"combo {oid}: order unreadable; state "
                                                 f"unknown (reconcile before trading)")
        n = filled_qty(o)
        if status_of(o) not in TERMINAL:     # cancel didn't take: it may still fill
            return OrderResult("unknown", filled_qty=n,
                               detail=f"combo {oid} still {status_of(o)} after cancel; "
                                      "not sending another order")
        by_sym = {ac.occ_unpadded(x.get("symbol") or ""): x for x in o.get("legs") or []}
        prices = {}
        for l in legs:
            px = _f((by_sym.get(occ(l)) or {}).get("filled_avg_price"))
            if px is not None:
                prices[l["role"]] = abs(px)
        if n and len(prices) < len(legs):
            return OrderResult("unknown", filled_qty=n,
                               detail=f"combo {oid} filled {n} but leg prices missing: "
                                      f"{sorted(prices)}; reconcile")
        status = "filled" if n >= qty else ("partial" if n else "unfilled")
        return OrderResult(status, n, prices, mids,
                           f"alpaca combo {oid} {status_of(o)} {n}/{qty} at limit "
                           f"{body['limit_price']}", order_id=oid)

    async def single(self, leg: dict, side: str, qty: int, limit: float, *,
                     max_age: float | None = None, market: bool = False,
                     window: float | None = None) -> OrderResult:
        """One single-leg DAY order, polled for a few seconds then cancelled (confirmed).
        ``market`` sends a MARKET order (``limit`` is then only the reference price for
        the log); a confirmed stop's close on a sane quote."""
        mids = self._mids([leg], max_age)
        if isinstance(mids, str):
            return OrderResult("unfilled", detail=mids)
        opening = side == leg["action"]
        # The canonical OCC suffix is the 6-digit expiry, right and 8-digit strike.
        tick = option_tick(limit, occ(leg)[:-15])
        px = L.round_to_tick(limit, tick, "up" if side == "BUY" else "down")
        if side == "SELL":
            px = max(px, 0.01)
        if px <= 0:
            return OrderResult("unfilled", detail=f"no valid {side} limit ({limit})")
        intent = f"{'buy' if side == 'BUY' else 'sell'}_to_{'open' if opening else 'close'}"
        body = {"symbol": occ(leg), "qty": str(int(qty)), "side": side.lower(),
                "type": "limit", "time_in_force": "day", "limit_price": f"{px:.2f}",
                "position_intent": intent}
        if market:
            body["type"] = "market"
            del body["limit_price"]
        oid, why, unknown = await self._submit(body, f"leg_{intent}", qty)
        if oid is None:
            return OrderResult("unknown" if unknown else "rejected",
                               detail=f"{intent} not placed: {why}")
        o = await self._settle_order(oid, window)
        if o is None:
            return OrderResult("unknown", detail=f"{intent} {oid}: order unreadable; state "
                                                 f"unknown (reconcile before trading)")
        n = filled_qty(o)
        if status_of(o) not in TERMINAL:     # cancel didn't take: it may still fill
            return OrderResult("unknown", filled_qty=n,
                               detail=f"{intent} {oid} still {status_of(o)} after cancel; "
                                      "not sending another order")
        fill = _f(o.get("filled_avg_price"))
        if n and fill is None:
            return OrderResult("unknown", filled_qty=n,
                               detail=f"{intent} {oid} filled {n} without a price; reconcile")
        status = "filled" if n >= qty else ("partial" if n else "unfilled")
        return OrderResult(status, n, {leg["role"]: abs(fill)} if n else {}, mids,
                           f"alpaca {intent} {oid} {status_of(o)} {n}/{qty} @ "
                           f"{fill if fill is not None else '-'} "
                           f"({'market, ref ' if market else 'limit '}{px:.2f})",
                           order_id=oid)

    async def cancel_all(self) -> int:
        """Cancel every order this executor left working (normally none)."""
        n = 0
        for oid in list(self._working):
            o = await self._cancel_confirmed(oid)
            if o is None or status_of(o) in TERMINAL:
                self._working.discard(oid)
            n += 1
        return n

    # --- reconciliation hooks (used by the runner) -----------------------------
    # --- broker-side stops ----------------------------------------------------------
    async def place_stop(self, leg: dict, qty: int, stop_price: float,
                         limit_price: float) -> OrderResult:
        """A resting buy_to_close STOP-LIMIT DAY order for a short leg: triggers at
        ``stop_price``, then buys at ``limit_price`` or better (never chases a stub offer
        past it). Not added to ``_working``: ``cancel_all`` after each close must never
        cancel it. A price off the contract's option tick (XSP: $0.05 from $3.00) is
        never sent, since Alpaca would refuse it: the result is "rejected", so the runner
        alerts and its own stop keeps watching the leg."""
        root = occ(leg)[:-15]
        for name, px in (("stop", stop_price), ("limit", limit_price)):
            tick = option_tick(px, root)
            if px <= 0 or abs(round(px / tick) * tick - px) > 1e-6:
                return OrderResult("rejected", detail=f"stop not placed: {name} price "
                                                      f"{px} is off the {root} tick {tick:.2f}")
        body = {"symbol": occ(leg), "qty": str(int(qty)), "side": "buy", "type": "stop_limit",
                "stop_price": f"{stop_price:.2f}", "limit_price": f"{limit_price:.2f}",
                "time_in_force": "day", "position_intent": "buy_to_close"}
        # One immediate lookup only: the runner keeps looking an unknown stop up by its
        # ref (and its own stop keeps watching the leg) instead of blocking here.
        oid, why, unknown, ref = await self._submit_ref(body, "leg_buy_to_close_stop", qty,
                                                        lookup_wait=0.0)
        if oid is None:
            return OrderResult("unknown" if unknown else "rejected",
                               detail=f"stop not placed: {why}", ref=ref if unknown else "")
        return OrderResult("placed", detail=f"alpaca stop-limit {oid} buy_to_close x{qty} "
                                            f"@ stop {stop_price:.2f} limit {limit_price:.2f}",
                           order_id=oid)

    async def read_order(self, order_id: str) -> dict | None:
        return await self.port.get_order(order_id)

    async def find_order(self, ref: str) -> tuple[str, dict | None]:
        """Look an order up by its client ref: ("found", order) | ("missing", None) |
        ("error", None) (a failed lookup proves nothing)."""
        return await self.port.find_by_ref(ref)

    async def orders_on(self, leg: dict, *, open_only: bool) -> list[dict]:
        """The app's orders on this leg's symbol (open only, or all with their fills).
        Raises on a read error."""
        sym = occ(leg)
        rows = await self.port.orders_on(sym, open_only=open_only)
        return [o for o in rows if ac.occ_unpadded(o.get("symbol") or "") == sym and o.get("id")]

    async def position_of(self, leg: dict) -> int:
        """Alpaca's app-owned net quantity in this leg's contract (raises on a read error)."""
        held = await self.port.positions(include_expired=True)
        return int(held.get(occ(leg), 0))

    async def sweep_leg(self, leg: dict, keep: set | frozenset = frozenset()
                        ) -> tuple[list[dict], str | None, list[str]]:
        """Cancel (confirmed) every app order resting on this leg's symbol except
        ``keep``. Returns (final order states, list_error, stuck ids): the finals carry
        any fill that landed before the cancel, so the caller can book it. A list_error
        means nothing was checked (retry); stuck ids are cancels never confirmed."""
        try:
            resting = await self.orders_on(leg, open_only=True)
        except Exception as exc:  # noqa: BLE001
            return [], f"could not list open Alpaca orders: {type(exc).__name__}: {exc}", []
        finals, stuck = [], []
        for o in resting:
            oid = str(o["id"])
            if oid in keep:
                continue
            final = await self._cancel_confirmed(oid)
            if final is None or status_of(final) not in TERMINAL:
                stuck.append(oid)
            finals.append(final or o)
        return finals, None, stuck

    async def cancel_order_confirmed(self, order_id: str) -> dict | None:
        """Cancel and re-read until terminal (a fill can land during the cancel)."""
        return await self._cancel_confirmed(order_id)

    async def check_positions(self, expected: dict[str, int]) -> list[str]:
        """Compare the session's expected net quantity per OCC symbol (from its own
        order fills) with what the app's tagged Alpaca fills say. Expired contracts are
        included: this checks a specific session's symbols, before or after the close.
        Returns discrepancies (empty = match)."""
        try:
            held = await self.port.positions(include_expired=True)
        except Exception as exc:  # noqa: BLE001 - unreadable broker fails closed
            return [f"Alpaca ledger unreadable: {type(exc).__name__}: {exc}"]
        return [f"{sym}: Alpaca {int(held.get(sym, 0)):+d} vs session {want:+d}"
                for sym, want in sorted(expected.items()) if int(held.get(sym, 0)) != want]

    async def cancel_working_for(self, legs: list[dict],
                                 keep: set | frozenset = frozenset()) -> tuple[int, str | None]:
        """Cancel app-owned open orders on this session's symbols (left by a crash),
        except the ids in ``keep`` (the session's recorded broker-side stops).
        Returns (cancelled, problem). A failed listing or an unconfirmed cancel is a
        problem: the caller fails closed (an old stop may still be live)."""
        syms = {occ(l) for l in legs}
        try:
            orders = await self.port.open_orders()
        except Exception as exc:  # noqa: BLE001
            return 0, f"could not list open Alpaca orders: {type(exc).__name__}: {exc}"
        n, stuck = 0, []
        for o in orders:
            touched = {ac.occ_unpadded(x.get("symbol") or "") for x in o.get("legs") or []}
            touched.add(ac.occ_unpadded(o.get("symbol") or ""))
            if touched & syms and o.get("id") and str(o["id"]) not in keep:
                final = await self._cancel_confirmed(str(o["id"]))
                if final is None or status_of(final) not in TERMINAL:
                    stuck.append(str(o["id"]))
                n += 1
        return n, (f"cancel not confirmed for {stuck}" if stuck else None)
