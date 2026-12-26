"""Order routing to the Alpaca PAPER account, gated by ENABLE_LIVE_ORDERS (default OFF).

The paper account is SHARED, so the app only ever submits, cancels and counts orders it
created: every submit carries `client_order_id = tag(ref)` (`tsys-` + order-store ref).

OFF -> no network order call; a simulated fill at the sanity-guarded facade mid is returned
       (transmitted: False, paper: True). A missing mid means NO fill, never a made-up price.
ON  -> check order on every transmit path: quantity -> gate -> paper lock
       (`trading_base()`; a non-paper host is refused before any intent row or request) ->
       durable `record_intent` -> POST /v2/orders (tagged) -> `mark_perm_id(ref, alpaca_id)`.
       Alpaca has no dry-run; a 4xx rejection returns transmitted: False with its message.

Return shapes match the old app/engine/execution.py so callers don't change.

`flatten_all` (kill switch) cancels and closes ONLY app-owned orders/quantities, each
close a tagged order on the same paper-lock -> intent -> transmit path; it never uses
Alpaca's bulk DELETE /v2/orders or /v2/positions."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime

import httpx

from app.broker import alpaca_client as ac
from app.broker.alpaca_client import AlpacaError, NotArmedError, PaperLockError
from app.config import get_settings

logger = logging.getLogger("trading.broker.orders")


def _latency_request(fn):
    """Measure the order layer's own time before the POST (broker.latency)."""
    from app.broker.latency import timed_request
    return timed_request(fn)

BLOCKED_DETAIL = "blocked: Alpaca live endpoint locked (paper only)"
NO_KEYS_DETAIL = "blocked: Alpaca paper keys not configured"
LIVE_BLOCKED_DETAIL = "blocked: the Alpaca base URL is not the live host (live mode lock)"
LIVE_NO_KEYS_DETAIL = "blocked: Alpaca live keys not configured"


def _blocked_detail() -> str:
    from app.broker import account_mode
    return LIVE_BLOCKED_DETAIL if account_mode.is_live() else BLOCKED_DETAIL


def _no_keys_detail() -> str:
    from app.broker import account_mode
    return LIVE_NO_KEYS_DETAIL if account_mode.is_live() else NO_KEYS_DETAIL
MAX_COMBO_LEGS = 4          # Alpaca mleg limit; never split a combo
_CANCEL_WAIT = 5.0          # seconds to wait for cancelled orders to leave the book
_CANCEL_STEP = 0.25
_FLATTEN_WAIT = 10.0        # seconds the kill switch polls the app ledger for close fills
_FLATTEN_STEP = 0.5
_LOOKUP_ERRORS = (AlpacaError, httpx.HTTPError)
_TERMINAL = {"canceled", "expired", "rejected", "replaced", "done_for_day"}  # order ended

_INTENT_TO_ACTION = {
    "enter_long": "BUY", "exit_short": "BUY",
    "exit_long": "SELL", "enter_short": "SELL",
}


def intent_to_action(intent: str) -> str:
    try:
        return _INTENT_TO_ACTION[intent]
    except KeyError:
        raise ValueError(f"Unknown order intent: {intent}")


# --- indirection points (tests monkeypatch these) ---------------------------
async def _mid(symbol: str) -> float | None:
    from app.marketdata.facade import stock_quote
    q = await stock_quote(symbol)
    return (q or {}).get("price")


# --- Alpaca transmit plumbing -------------------------------------------------
def _observer_blocked() -> dict | None:
    """The blocked dict while another backend holds the single-trader lock: this process
    is an observer and refuses every order path, simulated fills included."""
    from app.engine import trader_lock
    if trader_lock.is_observer():
        logger.error("Order refused: %s", trader_lock.detail())
        return {"transmitted": False, "detail": trader_lock.detail()}
    return None


def _unarmed_blocked() -> dict | None:
    """The blocked dict when this process isn't the armed live service (ADR-0029). Asks the
    one gate every write passes, ``trading_base``; its other refusals have their own text."""
    try:
        ac.trading_base()
    except NotArmedError as exc:
        logger.error("Order refused: %s", exc)
        return _not_armed(exc)
    except PaperLockError:
        pass
    return None


def _not_armed(exc: Exception) -> dict:
    """``not_armed``: nothing is wrong with the order, this process may not send it. A caller
    that keeps state must leave it to be sent by the live service, not mark it failed."""
    return {"transmitted": False, "detail": f"blocked: {exc}", "not_armed": True}


def _paper_lock_blocked() -> dict | None:
    """The blocked dict when routing can't go to Alpaca paper: another backend holds the
    trader lock, this process isn't armed (ADR-0029), no paper keys configured (refused
    before any request), or the configured host is not the paper host."""
    if (blocked := _observer_blocked()) is not None:
        return blocked
    if (blocked := _unarmed_blocked()) is not None:
        return blocked
    if not ac.configured():
        logger.error("Order refused: %s", _no_keys_detail())
        return {"transmitted": False, "detail": _no_keys_detail()}
    try:
        ac.trading_base()
    except PaperLockError:
        from app.broker import account_mode
        logger.error("Order refused: Alpaca base URL is not %s (%s mode lock)",
                     account_mode.expected_host(), account_mode.mode())
        return {"transmitted": False, "detail": _blocked_detail()}
    return None


def _market_body(symbol: str, qty: int, side: str, position_intent: str | None = None) -> dict:
    """Single-symbol market DAY order body (equity, or a single option leg when
    `position_intent` is given, e.g. sell_to_close)."""
    body = {"symbol": symbol, "qty": str(int(qty)), "side": side, "type": "market",
            "time_in_force": "day"}
    if position_intent:
        body["position_intent"] = position_intent
    return body


def _px(v: float) -> str:
    """Alpaca rejects sub-penny prices; strategy stop/target levels are unrounded floats."""
    return str(round(float(v), 2))


def _is_duplicate_coid(exc: AlpacaError) -> bool:
    msg = (exc.message or "").lower()
    return exc.status in (409, 422) and "client_order_id" in msg and (
        "unique" in msg or "duplicate" in msg or "exist" in msg)


async def _resolve_duplicate(ref: str, what: str) -> dict:
    """A retry reused `ref` and Alpaca already holds an order with that client_order_id:
    the earlier POST landed. Report THAT order instead of sending a second one."""
    from app.engine.order_store import mark_perm_id
    try:
        o = await ac.request("GET", "/v2/orders:by_client_order_id",
                             params={"client_order_id": ac.tag(ref)})
    except (AlpacaError, httpx.HTTPError) as exc:
        logger.error("%s: duplicate client_order_id lookup failed (ref %s): %r", what, ref, exc)
        return {"transmitted": False, "unknown_state": True, "ref": ref,
                "detail": f"duplicate client_order_id, lookup failed; order state unknown, "
                          f"ref {ref}"}
    o = o or {}
    status = o.get("status")
    try:
        filled = float(o.get("filled_qty") or 0)
    except (TypeError, ValueError):
        filled = 0.0
    if status in _TERMINAL and filled == 0:
        logger.error("%s: earlier submit for ref %s ended %s", what, ref, status)
        return {"transmitted": False, "ref": ref,
                "detail": f"earlier submit for ref {ref} ended {status}"}
    oid = str(o.get("id") or "")
    if oid:
        await mark_perm_id(ref, oid)
    logger.warning("%s: ref %s already at Alpaca as %s (%s); not resubmitted",
                   what, ref, oid, status)
    return {"transmitted": True, "order_id": oid, "ref": ref}


async def _transmit(body: dict, ref: str, what: str) -> dict:
    """``_transmit_order`` with its timing recorded (broker.latency; measurement only)."""
    from app.broker import latency
    latency.on_submit_start(ref, what)
    out = await _transmit_order(body, ref, what)
    latency.on_submit_done(ref, out)
    return out


async def _transmit_order(body: dict, ref: str, what: str) -> dict:
    """POST a tagged order. Rejections and transport errors become transmitted: False
    (never paper) so the worker stays flat; the intent row keeps the ref for recon.
    A transport error or 5xx is flagged `unknown_state` (the POST may have landed): retry with
    the same `ref` so the client_order_id is identical; a duplicate-id rejection is then
    resolved to the existing order."""
    from app.engine.order_store import mark_perm_id
    if (blocked := _observer_blocked() or _unarmed_blocked()) is not None:
        return {**blocked, "ref": ref}
    body = {**body, "client_order_id": ac.tag(ref)}
    try:
        placed = await ac.request("POST", "/v2/orders", json=body, write=True)
    except NotArmedError as exc:     # disarmed between the check and the POST (shutdown)
        logger.error("%s refused: %s (ref %s)", what, exc, ref)
        return {**_not_armed(exc), "ref": ref}
    except PaperLockError:       # base URL changed between the check and the POST
        logger.error("%s refused by paper lock (ref %s)", what, ref)
        return {"transmitted": False, "detail": _blocked_detail(), "ref": ref}
    except AlpacaError as exc:
        if _is_duplicate_coid(exc):
            return await _resolve_duplicate(ref, what)
        if exc.status >= 500:
            # A server error does not prove the order was refused: it may have landed.
            # Keep the ref (unknown_state) so a retry reuses the same client_order_id.
            logger.error("%s: Alpaca HTTP %d (ref %s): %s", what, exc.status, ref,
                         exc.message)
            return {"transmitted": False, "ref": ref, "unknown_state": True,
                    "detail": f"Alpaca HTTP {exc.status} ({exc.message}); order state "
                              f"unknown, ref {ref}"}
        logger.error("%s rejected by Alpaca (ref %s): %s", what, ref, exc.message)
        # http_status lets a caller tell a rate limit (429: refused, retry later) from a
        # real rejection.
        return {"transmitted": False, "detail": f"rejected by Alpaca: {exc.message}",
                "ref": ref, "http_status": exc.status}
    except httpx.HTTPError as exc:
        logger.error("%s: Alpaca request failed (ref %s): %r", what, ref, exc)
        return {"transmitted": False, "ref": ref, "unknown_state": True,
                "detail": f"Alpaca request failed ({type(exc).__name__}); "
                          f"order state unknown, ref {ref}"}
    oid = str((placed or {}).get("id") or "")
    if oid:
        await mark_perm_id(ref, oid)
    return {"transmitted": True, "order_id": oid, "ref": ref}


# --- public order API ---------------------------------------------------------
@_latency_request
async def submit_equity_order(symbol: str, intent: str, quantity: int, *,
                              reason: str = "", ref: str | None = None) -> dict:
    """`ref`: reuse an existing order-store ref (retry after an unknown-state failure) so
    the client_order_id is identical and Alpaca refuses a duplicate."""
    if quantity <= 0:
        return {"transmitted": False, "detail": f"skipped: quantity {quantity}"}
    if (blocked := _observer_blocked()) is not None:
        return blocked
    action = intent_to_action(intent)
    s = get_settings()
    if not s.enable_live_orders:
        mid = await _mid(symbol)
        if mid is None:
            logger.warning("[PAPER] %s %s x%d — no quote, no fill", action, symbol, quantity)
            return {"transmitted": False, "paper": True, "fill_price": None,
                    "detail": f"paper {action} {symbol} x{quantity}: no quote, no fill"}
        logger.warning("[PAPER] %s %s x%d @ %.2f (%s) — simulated fill",
                       action, symbol, quantity, mid, reason)
        return {"transmitted": False, "paper": True, "fill_price": mid,
                "detail": f"paper {action} {symbol} x{quantity} @ {mid:.2f}"}
    if (blocked := _paper_lock_blocked()) is not None:
        return blocked
    from app.engine.order_store import record_intent
    if not ref:
        ref = await record_intent("", symbol, intent, quantity)   # durable BEFORE transmit
    out = await _transmit(_market_body(symbol, quantity, action.lower()), ref,
                          f"{action} {symbol}")
    out.setdefault("detail", f"LIVE {action} {symbol} x{quantity}")
    logger.warning("[LIVE] %s %s x%d (%s) -> %s", action, symbol, quantity, reason, out["detail"])
    return out


@_latency_request
async def submit_bracket_order(symbol: str, side: str, quantity: int, entry_price: float,
                               stop: float, target: float, *, reason: str = "") -> dict:
    if quantity <= 0:
        return {"transmitted": False, "detail": f"skipped: quantity {quantity}"}
    if side not in ("long", "short"):
        raise ValueError(f"Unknown side: {side!r}")
    if (blocked := _observer_blocked()) is not None:
        return blocked
    s = get_settings()
    if not s.enable_live_orders:
        logger.warning("[PAPER] BRACKET %s %s x%d entry~%.2f stop %.2f target %.2f (%s)",
                       side, symbol, quantity, entry_price, stop, target, reason)
        return {"transmitted": False, "paper": True, "bracket": True,
                "detail": f"paper bracket {side} {symbol} x{quantity} "
                          f"(stop {stop:.2f} / target {target:.2f})",
                "stop": stop, "target": target}
    if (blocked := _paper_lock_blocked()) is not None:
        return blocked
    from app.engine.order_store import record_intent
    intent = "enter_long" if side == "long" else "enter_short"
    ref = await record_intent("", symbol, intent, quantity)
    out = await _transmit({"symbol": symbol, "qty": str(int(quantity)),
                           "side": "buy" if side == "long" else "sell", "type": "market",
                           "time_in_force": "gtc", "order_class": "bracket",
                           "take_profit": {"limit_price": _px(target)},
                           "stop_loss": {"stop_price": _px(stop)}},
                          ref, f"BRACKET {side} {symbol}")
    if not out["transmitted"]:
        return out
    logger.warning("[LIVE BRACKET] %s %s x%d stop %.2f target %.2f (%s)",
                   side, symbol, quantity, stop, target, reason)
    return {"transmitted": True, "bracket": True, "parent_order_id": out["order_id"],
            "ref": ref, "detail": f"LIVE bracket {side} {symbol} x{quantity}",
            "stop": stop, "target": target}


_OCC = re.compile(r"^([A-Z]+)\d{6}[CP]\d{8}$")


def _matches(o: dict, symbol: str) -> bool:
    """Order (or any of its legs) is for `symbol`; an underlying also matches its options."""
    want = ac.occ_unpadded(symbol).upper()
    syms = [o.get("symbol")] + [l.get("symbol") for l in (o.get("legs") or [])]
    for raw in syms:
        sym = ac.occ_unpadded(raw or "").upper()
        if not sym:
            continue
        if sym == want:
            return True
        m = _OCC.match(sym)
        if m and m.group(1) == want:
            return True
    return False


async def _lingering(symbol: str | None = None) -> list[dict]:
    """App-owned orders/legs for `symbol` (None = any symbol) still on the book. Unlike
    the ledger's open set this includes `pending_cancel`: Alpaca DELETE is async (204 ->
    pending_cancel -> canceled) and shares stay reserved until the cancel settles."""
    from app.broker.ledger import OPEN_STATUSES, app_orders
    live = OPEN_STATUSES | {"pending_cancel"}
    out: list[dict] = []
    for parent in await app_orders("all"):
        if parent.get("status") in live and (symbol is None or _matches(parent, symbol)):
            out.append(parent)
        if parent.get("order_class") == "mleg":
            continue
        out.extend(l for l in parent.get("legs") or []
                   if l.get("status") in live and (symbol is None or _matches(l, symbol)))
    return out


async def cancel_symbol_orders(symbol: str) -> dict:
    """Cancel app-owned open orders for `symbol` (incl. resting bracket legs), then wait
    until they leave the book — Alpaca reserves shares for open bracket legs, so the exit
    that follows would otherwise reject."""
    if (blocked := _observer_blocked()) is not None:
        return {"cancelled": 0, "detail": blocked["detail"]}
    s = get_settings()
    if not s.enable_live_orders:
        return {"cancelled": 0, "paper": True}
    if (blocked := _paper_lock_blocked()) is not None:
        return {"cancelled": 0, "detail": blocked["detail"]}
    from app.broker.ledger import app_open_orders
    orders, owned = await app_open_orders()
    cancelled = 0
    for o in orders:
        oid = o.get("id")
        if oid not in owned or not _matches(o, symbol):
            continue
        try:
            await ac.request("DELETE", f"/v2/orders/{oid}", write=True)
            cancelled += 1
        except (AlpacaError, httpx.HTTPError, PaperLockError) as exc:
            # e.g. the OCO sibling of a leg just cancelled is no longer cancelable
            logger.warning("Cancel of app order %s (%s) failed: %r", oid, symbol, exc)
    deadline = time.monotonic() + _CANCEL_WAIT
    while True:
        try:
            still = await _lingering(symbol)
        except (AlpacaError, httpx.HTTPError) as exc:
            logger.warning("Open-order check after cancel failed for %s: %r", symbol, exc)
            still = [True]
        if not still:
            return {"cancelled": cancelled}
        if time.monotonic() >= deadline:
            logger.warning("App orders for %s still open %.1fs after cancel", symbol,
                           _CANCEL_WAIT)
            return {"cancelled": cancelled, "pending": True}
        await asyncio.sleep(_CANCEL_STEP)


def occ_symbol_for(underlying: str, expiry, strike: float, right: str) -> str:
    """Unpadded OCC option symbol (Alpaca format): root + yymmdd + C/P + strike*1000
    zero-padded to 8 digits, e.g. QQQ260807C00725000."""
    ymd = expiry.strftime("%y%m%d")
    k = f"{int(round(float(strike) * 1000)):08d}"
    return f"{underlying.upper().strip()}{ymd}{right.upper()}{k}"


def parse_occ(symbol: str) -> tuple[str, "date", str, float] | None:
    """(root, expiry, right, strike) from an unpadded/padded OCC symbol, else None."""
    from datetime import date as _date
    m = re.match(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$", ac.occ_unpadded(symbol))
    if not m:
        return None
    root, yy, mm, dd, right, k = m.groups()
    return root, _date(2000 + int(yy), int(mm), int(dd)), right, int(k) / 1000.0


async def _submit_before_cutoff(body: dict, ref: str, what: str, cutoff: datetime | None) -> dict:
    # Check after the asynchronous preflight and durable intent write, immediately before submission.
    if cutoff is not None and time.time() >= cutoff.timestamp():
        from app.engine.order_store import set_status
        await set_status(ref, "rejected")
        return {"transmitted": False, "detail": "Session cutoff reached", "ref": ref}
    return await _transmit(body, ref, what)


@_latency_request
async def submit_option_order(symbol: str, side: str, quantity: int, *,
                              limit_price: float | None = None,
                              position_intent: str, strategy_key: str = "",
                              reason: str = "", submit_before: datetime | None = None,
                              order_type: str = "limit", stop_price: float | None = None) -> dict:
    """Single-leg options DAY order on the same path as every other order:
    ENABLE_LIVE_ORDERS gate -> paper lock -> durable intent row -> tagged POST.
    ``order_type`` "limit" (needs ``limit_price``), "stop" (a STOP market order that
    triggers at ``stop_price``), "stop_limit" (triggers at ``stop_price``, then rests as
    a limit at ``limit_price``, e.g. a broker-side buy_to_close stop) or "market" (no
    prices; a confirmed stop's close). Returns the
    _transmit dict (order_id, ref) or transmitted False."""
    q = int(quantity)
    if q < 1:
        return {"transmitted": False, "detail": "quantity < 1"}
    side = side.lower()
    if side not in ("buy", "sell") or position_intent not in (
            "buy_to_open", "buy_to_close", "sell_to_open", "sell_to_close") \
            or not position_intent.startswith(side):
        return {"transmitted": False, "detail": f"bad side/intent {side}/{position_intent}"}
    needs_limit = order_type in ("limit", "stop_limit")
    needs_stop = order_type in ("stop", "stop_limit")
    if order_type not in ("limit", "stop", "stop_limit", "market") \
            or needs_limit and (limit_price is None or limit_price <= 0) \
            or needs_stop and (stop_price is None or stop_price <= 0) \
            or order_type == "stop_limit" and side == "buy" and limit_price < stop_price \
            or order_type == "stop_limit" and side == "sell" and limit_price > stop_price:
        return {"transmitted": False, "detail": f"bad {order_type} order price"}
    if (blocked := _observer_blocked()) is not None:
        return blocked
    if not get_settings().enable_live_orders:
        return {"transmitted": False, "detail": "blocked: order routing is off "
                                                "(ENABLE_LIVE_ORDERS)"}
    if (blocked := _paper_lock_blocked()) is not None:
        return blocked
    from app.engine.order_store import record_intent
    sym = ac.occ_unpadded(symbol)
    body = {"symbol": sym, "qty": str(q), "side": side, "type": order_type,
            "time_in_force": "day", "position_intent": position_intent}
    if needs_limit:
        body["limit_price"] = _px(limit_price)
    if needs_stop:
        body["stop_price"] = _px(stop_price)
    ref = await record_intent(strategy_key, sym[:16], position_intent, q)
    out = await _submit_before_cutoff(body, ref, f"OPTION {position_intent} {sym}", submit_before)
    from app.broker.account_mode import account_label
    logger.warning("[" + account_label().upper() + "] %s %s %s x%d @ %s (%s) -> %s", order_type, position_intent,
                   sym, q, "/".join(body[k] for k in ("stop_price", "limit_price") if k in body) or "MKT",
                   reason,
                   out.get("detail") or out.get("order_id"))
    return out


async def _no_account_position(occs: list[str]) -> bool:
    """True only when the shared account holds none of these contracts (one
    /v2/positions read, not the paged order history). Any position in a leg, or a
    failed read, sends the caller back to the full ledger check, so an "open" claim can
    never add to or reverse an existing position."""
    try:
        # Strict read: only a JSON list proves the account's positions (an empty or
        # malformed reply must not read as "flat").
        rows = await ac.request("GET", "/v2/positions")
        if not isinstance(rows, list):
            raise ValueError(f"unexpected /v2/positions reply: {type(rows).__name__}")
        held = {ac.occ_unpadded(str(r.get("symbol") or "")) for r in rows
                if isinstance(r, dict) and float(r.get("qty") or 0) != 0}
    except Exception as exc:  # noqa: BLE001 - unreadable: use the ledger, never assume flat
        logger.warning("Combo explicit open: account positions unreadable (%r); "
                       "using the ledger check", exc)
        return False
    busy = [o for o in occs if ac.occ_unpadded(o) in held]
    if busy:
        logger.warning("Combo explicit open: the account already holds %s; using the "
                       "ledger check", busy)
        return False
    return True


@_latency_request
async def submit_combo_order(underlying: str, legs: list[dict], *, net_price: float | None = None,
                             action: str = "BUY", reason: str = "", quantity: int = 1,
                             strategy_key: str = "", submit_before: datetime | None = None,
                             position_intent: str | None = None) -> dict:
    """Multi-leg options order (Alpaca `mleg`). Each leg = {expiry(date), strike, right,
    action}. Per-leg position_intent: (buy|sell) + (_to_close if the APP'S OWN net
    position in that OCC symbol is on the opposite side, else _to_open) — never the shared
    account's positions. Limit at the net price if given (signed, see below), else market.

    ``position_intent="open"`` (ADR-0010 step 4b): the caller states every leg OPENS.
    When the shared account holds none of the legs (one /v2/positions read) the app
    ledger is not read (a full order-history scan per try); if it holds any of them, or
    the read fails, the full ledger check decides as usual, so a wrong claim can never
    add to an opposite position. Only a caller that always opens may pass it (the XSP
    entry); closes, unwinds and the kill switch never do. The gate, paper lock,
    observer check and intent row are unchanged."""
    if position_intent not in (None, "open"):
        return {"transmitted": False,
                "detail": f"rejected: position_intent must be 'open' or omitted, got {position_intent!r}"}
    if not legs:
        return {"transmitted": False, "detail": "no legs"}
    if len(legs) > MAX_COMBO_LEGS:
        return {"transmitted": False,
                "detail": f"rejected: Alpaca multi-leg orders allow at most "
                          f"{MAX_COMBO_LEGS} legs (got {len(legs)}); not split"}
    if (blocked := _observer_blocked()) is not None:
        return blocked
    s = get_settings()
    if not s.enable_live_orders:
        logger.warning("[PAPER] COMBO %s %s x%d legs net~%s (%s)",
                       action, underlying, len(legs), net_price, reason)
        return {"transmitted": False, "paper": True, "legs": len(legs),
                "detail": f"paper combo {action} {underlying} {len(legs)} legs"}
    if (blocked := _paper_lock_blocked()) is not None:
        return blocked
    from app.broker.ledger import app_net_positions
    from app.engine.order_store import record_intent
    q = max(1, int(quantity))
    occs = [occ_symbol_for(underlying, spec["expiry"], spec["strike"], spec["right"])
            for spec in legs]
    fast_open = position_intent == "open" and await _no_account_position(occs)
    if fast_open:
        app_net: dict = {}                     # caller-stated opening on flat legs: no ledger scan
    else:
        try:
            app_net = await app_net_positions()
        except (AlpacaError, httpx.HTTPError) as exc:
            logger.error("Combo %s: app position lookup failed: %r", underlying, exc)
            return {"transmitted": False, "legs": len(legs),
                    "detail": f"app position lookup failed: {exc}"}
    alp_legs = []
    for spec in legs:
        occ = occ_symbol_for(underlying, spec["expiry"], spec["strike"], spec["right"])
        side = "buy" if spec["action"].upper() == "BUY" else "sell"
        held = app_net.get(occ, 0)
        closing = held < 0 if side == "buy" else held > 0
        alp_legs.append({"symbol": occ, "ratio_qty": "1", "side": side,
                         "position_intent": f"{side}_to_{'close' if closing else 'open'}"})
    body: dict = {"order_class": "mleg", "qty": str(q),
                  "type": "limit" if net_price is not None else "market"}
    if net_price is not None:
        # Alpaca mleg sign convention, verified on this paper account (QQQ 2026-11-03;
        # index option test order ef205d21 on 2026-11-24): positive limit = the most debit
        # paid (BUY), negative = the least credit accepted (SELL).
        net = round(abs(float(net_price)), 2)
        body["limit_price"] = str(net if action.upper() == "BUY" else -net)
    body.update({"time_in_force": "day", "legs": alp_legs})
    ref = await record_intent(strategy_key, underlying, f"combo_{action.lower()}", q)
    out = await _submit_before_cutoff(body, ref, f"COMBO {action} {underlying}", submit_before)
    out["legs"] = len(legs)
    out.setdefault("detail", f"LIVE combo {action} {underlying} {len(legs)} legs")
    logger.warning("[LIVE COMBO] %s %s %d legs net %s (%s) -> %s",
                   action, underlying, len(legs), net_price, reason, out["detail"])
    return out


def _epoch_ms(ts: str | None) -> int | None:
    """Alpaca RFC3339 timestamps (up to 9 fractional digits, 'Z') -> epoch ms."""
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        logger.warning("Unparseable Alpaca timestamp %r", ts)
        return None


async def poll_bracket_fill(symbol: str, ref=None, *, since_ms: int | None = None) -> dict | None:
    """Decided from the APP'S bracket order (the account is shared, so its position says
    nothing). `ref` is the stored parent_order_id (Alpaca order id). When `ref` is not
    found, the fallback takes the latest app bracket for the symbol submitted at/after
    `since_ms` (the trade's entry time), never an older one from a previous trade.
    - an exit child filled -> {price, ms, reason: "stop" | "target"}
    - None only while genuinely holding: an exit child is still live (or the entry is
      still working)
    - {price: None, ms: None, reason: "bracket"} for a dead bracket: no app bracket for
      the ref/symbol, the parent ended unfilled (canceled/rejected/expired), or the entry
      filled but every exit child ended without a fill
    - {..., reason: "error"} on a lookup error (transient; retried next cycle)
    Paper mode -> None (the worker simulates fills on 1m bars, unchanged)."""
    s = get_settings()
    if not s.enable_live_orders:
        return None
    from app.broker.ledger import app_orders
    try:
        orders = await app_orders("all")
    except (AlpacaError, httpx.HTTPError) as exc:  # transient, distinct from "no fill"
        logger.warning("Bracket fill lookup failed for %s: %r", symbol, exc)
        return {"price": None, "ms": None, "reason": "error"}
    want = ac.occ_unpadded(symbol).upper()
    parent = next((o for o in orders if ref and o.get("id") == ref), None)
    if parent is None:   # newest first -> the latest app bracket for the symbol
        def recent(o: dict) -> bool:
            if since_ms is None:
                return True
            at = _epoch_ms(o.get("submitted_at") or o.get("created_at"))
            return at is not None and at >= since_ms
        parent = next((o for o in orders if o.get("order_class") == "bracket"
                       and ac.occ_unpadded(o.get("symbol") or "").upper() == want
                       and recent(o)), None)
    dead = {"price": None, "ms": None, "reason": "bracket"}
    if parent is None:
        logger.error("No app bracket found for %s (ref %s)", symbol, ref)
        return dead
    legs = parent.get("legs") or []
    for child in legs:
        if child.get("status") != "filled":
            continue
        kind = {"stop": "stop", "limit": "target"}.get(child.get("type"))
        if kind is None:
            continue
        price = child.get("filled_avg_price")
        return {"price": float(price) if price not in (None, "") else None,
                "ms": _epoch_ms(child.get("filled_at")), "reason": kind}
    live_child = any(c.get("status") not in _TERMINAL and c.get("status") != "filled"
                     for c in legs)
    if parent.get("status") in _TERMINAL:
        # A partially filled then canceled entry still has live exits for the filled qty.
        try:
            entry_filled = float(parent.get("filled_qty") or 0) > 0
        except (TypeError, ValueError):
            entry_filled = False
        if entry_filled and live_child:
            return None
        logger.error("App bracket %s for %s ended %s without a live or filled exit",
                     parent.get("id"), symbol, parent.get("status"))
        return dead
    if parent.get("status") == "filled" and not live_child:
        logger.error("App bracket %s for %s: entry filled but no exit child is live or "
                     "filled", parent.get("id"), symbol)
        return dead
    return None


# --- kill switch ------------------------------------------------------------------
_UNREADABLE = "could not read the Alpaca broker (app positions unknown)"


def _fmt(net: dict[str, int]) -> str:
    return ", ".join(f"{sym} x{abs(q)}" for sym, q in sorted(net.items()))


async def _kill_close_ids() -> set[str]:
    """The kill's own working close of a pin day's delivered shares (order id and client
    id), kept by the next kill's cancel step; empty when unknown."""
    try:
        from app.engine.kill_share_close import _state
        st = await _state()
    except Exception:  # noqa: BLE001 - unknown: cancel as before
        return set()
    if st.get("status") not in ("sent", "sending"):
        return set()
    return {x for x in (st.get("order_id"), ac.tag(st["ref"]) if st.get("ref") else None) if x}


async def _cancel_app_orders(keep: set[str] | None = None
                             ) -> tuple[int, list[str], list[dict] | None]:
    """Cancel every app-owned open order, one DELETE per owned id (never the bulk
    cancel-all), then wait for them to leave the book (open bracket legs reserve shares,
    so closes sent before cancels settle would reject).

    Returns (cancelled, failures, lingering): `lingering` is the app orders still live
    after the wait, or None when that could not be checked. A failed DELETE only counts
    if that order is still open afterwards: cancelling one OCO bracket leg ends its
    sibling, whose own DELETE then 422s.

    ``keep``: order ids or client ids left working (the kill's own close of a pin day's
    delivered QQQ shares, ``kill_share_close``): canceling it would leave the lot open."""
    from app.broker.ledger import app_open_orders
    orders, owned = await app_open_orders()
    cancelled = 0
    errors: dict[str, str] = {}

    async def kept(o: dict) -> bool:
        if keep is not None:
            ids = keep
        elif o.get("symbol") == "QQQ" and o.get("order_class") != "mleg":
            # Read at cancel time, per order: the open's send records its client id BEFORE
            # it POSTs, so an order it just placed is recognized and left working.
            ids = await _kill_close_ids()
        else:
            return False
        return o.get("id") in ids or o.get("client_order_id") in ids
    for o in orders:
        oid = o.get("id")
        if oid not in owned or await kept(o):
            continue
        try:
            await ac.request("DELETE", f"/v2/orders/{oid}", write=True)
            cancelled += 1
        except (*_LOOKUP_ERRORS, PaperLockError) as exc:
            errors[oid] = str(exc)
            logger.warning("Kill switch: cancel of app order %s failed: %r", oid, exc)
    deadline = time.monotonic() + _CANCEL_WAIT
    while True:
        try:
            still, check_error = [o for o in await _lingering() if not await kept(o)], None
        except _LOOKUP_ERRORS as exc:
            still, check_error = [], exc
        if (not still and check_error is None) or time.monotonic() >= deadline:
            break
        await asyncio.sleep(_CANCEL_STEP)
    if check_error is not None:
        return cancelled, [f"open-order check failed ({check_error})"], None
    failures = []
    for o in still:
        oid = o.get("id")
        why = f": {errors[oid]}" if oid in errors else ""
        failures.append(f"order {oid} ({o.get('symbol')}) still open{why}")
    return cancelled, failures, still


# --- kill switch: fill-confirmed closes for index and SPY option spreads ------------
_IDX_THROUGH = 0.05        # limit this far through the touch
_IDX_ATTEMPT = 2.0         # seconds an attempt rests before it is cancelled and repriced
_IDX_GROUP_WAIT = 6.0      # retry window per group (shorts, then longs)
_IDX_QUOTE_WAIT = 2.0      # longest wait for one quote inside that window
_IDX_STEP = 0.25
_TERMINAL_ORDER = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}


def _protection_group(sym: str) -> str | None:
    """SPY wings protect SPY shorts; retain the existing group for cash-settled indices."""
    from app.broker.ledger import CASH_SETTLED_ROOTS
    p = parse_occ(sym)
    if p and p[0] in CASH_SETTLED_ROOTS:
        return "index"
    if p and p[0] == "SPY":
        return "SPY"
    return None


def is_index_option(sym: str) -> bool:
    return _protection_group(sym) == "index"


def is_guarded_option(sym: str) -> bool:
    """An option whose kill-switch close needs marketable limits and confirmed fills."""
    return _protection_group(sym) is not None


def index_option_tick(price: float) -> float:
    """$0.01 under $3.00, $0.05 from $3.00 (standard index option increments)."""
    return 0.01 if price < 3.0 - 1e-9 else 0.05


def _round_tick(x: float, up: bool, *, cash_settled: bool) -> float:
    import math
    t = index_option_tick(x) if cash_settled else 0.01
    n = math.ceil(x / t - 1e-9) if up else math.floor(x / t + 1e-9)
    return round(n * t, 2)


async def _index_option_quote(sym: str) -> tuple[float | None, float | None] | None:
    """(bid, ask) for an OCC option from the market-data facade (data only; no
    order ever goes to the data provider), or None when no quote is available (feed
    down): "unknown", never "no bid". Indirection point for tests."""
    p = parse_occ(sym)
    if p is None:
        return None
    root, exp, right, strike = p
    from app.marketdata.facade import option_nbbo
    return await option_nbbo(root, exp, strike, right)


async def _close_guarded_leg(sym: str, qty: int, side: str, deadline: float) -> dict:
    """Close ``qty`` of one option leg with marketable limits until filled or the
    deadline: price through the live touch, rest briefly, cancel (confirmed), reprice.
    Returns {"filled", "left", "settle" (long with no bid: left to settle), "error"}.
    Fills come only from Alpaca's own order state."""
    filled, error = 0, None
    intent = f"{side}_to_close"
    cash_settled = is_index_option(sym)
    while filled < qty and time.monotonic() < deadline:
        wait = max(0.05, min(_IDX_QUOTE_WAIT, deadline - time.monotonic()))
        try:
            quote = await asyncio.wait_for(_index_option_quote(sym), wait)
        except asyncio.TimeoutError:
            quote = None
        if quote is None:          # no market data: unknown, so retry (never "no bid")
            error = "no quote for the leg (market data unavailable)"
            await asyncio.sleep(_IDX_STEP)
            continue
        bid, ask = quote
        if side == "sell":
            if not bid or bid <= 0:
                if cash_settled:
                    return {"filled": filled, "left": qty - filled, "settle": True, "error": None}
                error = "long leg has no bid: physical-delivery exposure remains open"
                await asyncio.sleep(_IDX_STEP)
                continue
            limit = max(0.01, _round_tick(bid - _IDX_THROUGH, up=False, cash_settled=cash_settled))
        else:
            if not ask or ask <= 0:
                error = "short leg has no ask: cannot price a buy-to-close"
                await asyncio.sleep(_IDX_STEP)
                continue
            limit = _round_tick(ask + _IDX_THROUGH, up=True, cash_settled=cash_settled)
        error = None
        out = await submit_option_order(sym, side, qty - filled, limit_price=limit,
                                        position_intent=intent, reason="kill switch")
        oid = out.get("order_id")
        if not out.get("transmitted") or not oid:
            error = out.get("detail") or "close not transmitted"
            if out.get("unknown_state") or out.get("transmitted"):
                error = f"close state unknown ({error})"
                break
            await asyncio.sleep(_IDX_STEP)
            continue
        o, rest_until = None, min(deadline, time.monotonic() + _IDX_ATTEMPT)
        while time.monotonic() < rest_until:
            try:
                o = await ac.request("GET", f"/v2/orders/{oid}")
            except _LOOKUP_ERRORS:
                o = None
            if o and str(o.get("status") or "").lower() in _TERMINAL_ORDER:
                break
            await asyncio.sleep(_IDX_STEP)
        if not o or str(o.get("status") or "").lower() not in _TERMINAL_ORDER:
            try:
                await ac.request("DELETE", f"/v2/orders/{oid}", write=True)
            except (*_LOOKUP_ERRORS, PaperLockError):
                pass
            confirm_until = time.monotonic() + _CANCEL_WAIT     # time-bounded, not counted
            while True:
                try:
                    o = await ac.request("GET", f"/v2/orders/{oid}")
                except _LOOKUP_ERRORS:
                    o = None
                if (o and str(o.get("status") or "").lower() in _TERMINAL_ORDER) \
                        or time.monotonic() >= confirm_until:
                    break
                await asyncio.sleep(_IDX_STEP)
        if not o or str(o.get("status") or "").lower() not in _TERMINAL_ORDER:
            error = f"close order {oid} state unknown after cancel"
            break
        if o.get("status") == "replaced":
            error = f"close order {oid} was replaced; replacement state unknown"
            break
        try:
            order_fills = float(o["filled_qty"])
            if not order_fills.is_integer() or not 0 <= order_fills <= qty - filled:
                raise ValueError
            if o.get("status") == "filled" and order_fills != qty - filled:
                raise ValueError
            filled += int(order_fills)
        except (KeyError, TypeError, ValueError):
            error = f"close order {oid}: unreadable filled_qty"
            break
    if filled < qty and error is None:
        error = f"unfilled after {_IDX_GROUP_WAIT:g}s of marketable limits"
    return {"filled": filled, "left": qty - filled, "settle": False, "error": error}


async def transmitted_open_trades() -> dict[str, int]:
    """Open TradeRecords that were actually sent to Alpaca, as {symbol: signed qty}."""
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models import TradeRecord
    out: dict[str, int] = {}
    async with session_scope() as session:
        rows = (await session.execute(select(TradeRecord).where(
            TradeRecord.status == "open", TradeRecord.transmitted.is_(True)))).scalars().all()
        for r in rows:
            sign = 1 if (r.side or "").lower() in ("buy", "long") else -1
            out[r.symbol] = out.get(r.symbol, 0) + sign * int(r.quantity or 0)
    return out          # any transmitted open row counts, even if it nets to zero


PAST_CLOSE = "held to expiry, left for the broker's expiry booking"
# The kill stops the QQQ worker; the kill handler schedules the day's 16:04 classification
# once (QQQ LIVE, #161), so the evening still gets its pin alert and provisional P&L.
CLASSIFYING = "deferred: awaiting the 16:04 classification"
_CLASSIFY_MINUTES = 4          # the QQQ runner classifies a held day 4 minutes after the close


_QUEUED = {"new", "accepted", "pending_new", "accepted_for_bidding", "held", "partially_filled"}


async def _stock_order_states(stock_orders: dict[str, str], remaining: dict) -> str:
    """The real state of each share close still open: queued for the next open, or
    rejected/canceled (the delivered QQQ lot then stays open)."""
    out = []
    for sym, oid in stock_orders.items():
        if sym not in remaining:
            continue
        try:
            o = await ac.request("GET", f"/v2/orders/{oid}") or {}
            status = o.get("status") or "unknown"
        except Exception:  # noqa: BLE001 - the report must still be written
            status = "unknown"
        what = ("working until it fills" if status == "partially_filled"
                else "queued until it fills (out of hours: the next open)" if status in _QUEUED
                else "order state unknown; orders may be queued until market open"
                if status == "unknown" else f"order {status}")
        out.append(f"{sym} close {what}; the delivered share lot is still open" if sym == "QQQ"
                   else f"{sym} close {what}")
    return "; ".join(out)


def _past_close_label(syms) -> str:
    """Before the close + 4 min classification on the contracts' expiry day the day isn't
    classified yet; after it, it waits for the broker's booking."""
    from datetime import timedelta

    from app.broker.ledger import _close_on, _ET, _now, parse_occ_expiry
    now = _now().astimezone(_ET)
    for sym in syms:
        exp = parse_occ_expiry(sym)
        if exp == now.date() and now < datetime.combine(exp, _close_on(exp), _ET) + \
                timedelta(minutes=_CLASSIFY_MINUTES):
            return CLASSIFYING
    return PAST_CLOSE


def _in_expiry_window(sym: str) -> bool:
    """An option past its last close, before 09:30 ET on the next session day: the
    window in which a held-to-expiry leg is expected to sit unbooked (ADR-0022)."""
    from app.broker.ledger import _now, parse_occ_expiry
    from app.strategies.qqq_credit_spread.expiry import _awaiting_deadline
    exp = parse_occ_expiry(sym)
    until = _awaiting_deadline(exp) if exp else None
    return until is not None and _now() < until


async def _close_delivered_lot(sym: str, app_qty: int, qty: int, side: str, *,
                               failures: list, deferred: dict, closed: list,
                               sent_syms: set, stock_orders: dict) -> None:
    """The kill's close of a pin day's delivered QQQ lot (ADR-0022, the PM's 12-18 rule).
    The caller holds ``kill_share_close.lock()``. Out of hours (or before 09:30:05), beside
    a close already pending/sending/working, or while Alpaca is liquidating, record the
    pending close and send nothing; otherwise re-read the account and send min(app,
    account). Every step is guarded: a failure is reported, never raised."""
    from app.broker.ledger import account_positions
    from app.engine import kill_share_close
    from app.engine.order_store import record_intent
    try:
        state = await kill_share_close._state()
        pending = state.get("status") in ("pending", "sending")
        if not pending and state.get("status") == "sent":
            # the open's send (or an earlier kill) already has an order working
            pending = await kill_share_close.order_working(state.get("order_id"))
        if not pending and kill_share_close.can_send_now():
            # Alpaca is already liquidating: the pending path waits for it
            pending = await kill_share_close._alpaca_liquidating(side)
        if pending or not kill_share_close.can_send_now():
            # A queued DAY order and Alpaca's own liquidation can both fill at the open:
            # record the close and send it after the open from a fresh account read.
            if state.get("status") != "sent":
                await kill_share_close.record_pending()
            deferred[sym] = app_qty
            return
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{sym} x{abs(app_qty)} (pending close not recorded: {exc}; "
                        f"nothing sent)")
        return
    try:      # re-read the account just before sending (Alpaca may have just liquidated)
        now_qty = int(((await account_positions()).get(sym) or {}).get("qty") or 0)
    except _LOOKUP_ERRORS as exc:
        failures.append(f"{sym} x{abs(app_qty)} (account re-read failed: {exc})")
        return
    if now_qty == 0 or (now_qty > 0) != (app_qty > 0):
        failures.append(f"{sym} x{abs(app_qty)} (account position differs: {now_qty})")
        return
    qty = min(qty, abs(now_qty))
    try:
        ref = await record_intent("", sym[:16], "exit_long" if app_qty > 0 else "exit_short", qty)
        out = await _transmit(_market_body(sym, qty, side), ref, f"FLATTEN {side.upper()} {sym}")
    except Exception as exc:  # noqa: BLE001 — must attempt every position
        logger.error("Flatten failed for %s: %r", sym, exc)
        failures.append(f"{sym} x{qty} ({exc})")
        return
    if not out["transmitted"]:
        failures.append(f"{sym} x{qty} ({out.get('detail')})")
        return
    logger.warning("[FLATTEN-LIVE] %s %s x%d (ref %s)", side.upper(), sym, qty, ref)
    closed.append(f"{sym} x{qty}")
    sent_syms.add(sym)
    if out.get("order_id"):
        stock_orders[sym] = out["order_id"]
        try:
            await kill_share_close.record_sent(out["order_id"], ref)
        except Exception:  # noqa: BLE001 - the order is out; never stop here
            logger.exception("Recording the kill's QQQ share order failed")


async def flatten_all() -> str:
    """Kill-switch flatten of what the APP opened on the shared paper account.

    Gate ON: paper lock (refused before any request) -> cancel app-owned open orders ->
    hold (not close) any symbol with an app order still live, or every symbol if that
    can't be checked -> for each other app net position, a tagged market DAY close for the app quantity capped at
    the account's same-direction position (options: single leg, *_to_close) -> poll the
    app ledger up to _FLATTEN_WAIT seconds.
    Gate OFF: transmits nothing; raises if the app holds anything.
    Alpaca not configured (no keys): "No open positions." with no Alpaca call (gate ON or
    OFF) unless an open trade is marked transmitted — then the keys were removed after
    the app sent orders, the broker may still hold them, and it raises (not flat).
    Raises RuntimeError("Flatten incomplete: ...") when anything app-owned remains or the
    configured broker cannot be read, so the kill switch never reports flat on a guess."""
    from app.broker.ledger import account_positions, app_net_positions, option_past_close
    if (blocked := _observer_blocked()) is not None:
        # Not flat as far as this process can tell: the trading backend owns the orders.
        raise RuntimeError(f"Flatten incomplete: {blocked['detail']}")
    if (blocked := _unarmed_blocked()) is not None:
        # It can't close anything, so it never reports flat, with or without keys.
        raise RuntimeError(f"Flatten incomplete: nothing was sent, {blocked['detail']}")
    if not ac.configured():
        sent = await transmitted_open_trades()
        if sent:
            raise RuntimeError(f"Flatten incomplete: Alpaca is not configured but the app "
                               f"has transmitted open trade(s): {_fmt(sent)} (broker "
                               f"unreadable; not flat)")
        # An interrupted fly entry can have a live combo before it has TradeRecords.
        from app.strategies.iron_fly.store import has_unfinished
        if await has_unfinished("xsp_iron_fly"):
            raise RuntimeError("Flatten incomplete: Alpaca is not configured and the XSP "
                               "iron fly has an unresolved session")
        return "No open positions."
    s = get_settings()
    if not s.enable_live_orders:
        try:
            app_net = await app_net_positions()
            acct = await account_positions() if app_net else {}
        except _LOOKUP_ERRORS as exc:
            raise RuntimeError(f"Flatten incomplete: {_UNREADABLE} ({exc})") from exc
        # As below: QQQ legs flat at Alpaca before their expiry posts aren't "not flat".
        from app.engine.reconciliation import AWAITING, _awaiting_expiry
        awaiting = await _awaiting_expiry(app_net, acct)
        app_net = {k: v for k, v in app_net.items() if k not in awaiting}
        waiting = f"{AWAITING}: {_fmt(awaiting)} (flat at Alpaca, nothing sent); " \
            if awaiting else ""
        # As the live branch: the account holds at least the app's quantity, same side.
        held = {k: v for k, v in app_net.items()
                if option_past_close(k) and _in_expiry_window(k)
                and int((acct.get(k) or {}).get("qty") or 0) * v >= v * v}
        if held:
            app_net = {k: v for k, v in app_net.items() if k not in held}
            waiting += f"{_past_close_label(held)}: {_fmt(held)} (past the close, nothing sent); "
        if not app_net:
            return f"{waiting}No open positions."
        logger.warning("[FLATTEN-PAPER] would close %s — ENABLE_LIVE_ORDERS off",
                       _fmt(app_net))
        raise RuntimeError(f"Flatten incomplete: {waiting}not flat: {_fmt(app_net)} "
                           f"(paper: not transmitted)")
    if (blocked := _paper_lock_blocked()) is not None:
        raise RuntimeError(f"Flatten incomplete: {blocked['detail']}")

    failures: list[str] = []
    try:
        cancelled, cancel_failures, lingering = await _cancel_app_orders()
    except _LOOKUP_ERRORS as exc:
        cancelled, cancel_failures, lingering = 0, [f"open-order lookup failed ({exc})"], None
    failures += cancel_failures
    note = f"cancelled {cancelled} resting order(s); " if cancelled else ""
    try:
        app_net = await app_net_positions()
        acct = await account_positions()
    except _LOOKUP_ERRORS as exc:
        raise RuntimeError(f"Flatten incomplete: {note}{_UNREADABLE} ({exc}); "
                           f"{', '.join(failures) or 'no other failures'}") from exc

    # QQQ legs held through expiry that the account already shows flat in exactly the
    # app's quantity, before the broker's expiry activities post: nothing to close and
    # never ordered; reported as awaiting, not as a failure (the ledger keeps them).
    from app.engine.reconciliation import AWAITING, _awaiting_expiry
    awaiting = await _awaiting_expiry(app_net, acct)
    if awaiting:
        app_net = {k: v for k, v in app_net.items() if k not in awaiting}
        note += f"{AWAITING}: {_fmt(awaiting)} (flat at Alpaca, nothing sent); "
    expired: dict[str, int] = {}             # held to expiry, inside the booking window
    stock_orders: dict[str, str] = {}        # share closes sent: symbol -> order id
    deferred: dict[str, int] = {}            # delivered shares: closed at the open
    sent_syms: set[str] = set()              # symbols an order was sent for
    from app.engine import kill_share_close

    from app.engine.order_store import record_intent
    closed: list[str] = []
    settle_left: dict[str, int] = {}          # index longs with no bid: left to settle
    guarded_jobs: list[tuple[str, int, str]] = []
    # Include shorts skipped below due to resting orders or account mismatches.
    open_shorts = {s: group for s, q in app_net.items()
                   if q < 0 and (group := _protection_group(s)) is not None}
    # shorts first: buying back a spread's short leg before selling its long keeps the
    # account covered while it unwinds
    for sym, app_qty in sorted(app_net.items(), key=lambda kv: (kv[1] > 0, kv[0])):
        # A still-live app order (e.g. a resting stop-sell) could fill on top of the
        # close; on the shared account that trades the user's manual shares. Hold.
        if lingering is None:
            failures.append(f"{sym} x{abs(app_qty)} (held: app open orders could not be "
                            f"confirmed cancelled)")
            continue
        if any(_matches(o, sym) for o in lingering):
            failures.append(f"{sym} x{abs(app_qty)} (held: resting app order not cleared)")
            continue
        ap = acct.get(sym) or {}
        acct_qty = int(ap.get("qty") or 0)
        if acct_qty == 0 or (acct_qty > 0) != (app_qty > 0):
            failures.append(f"{sym} x{abs(app_qty)} (account position differs: {acct_qty})")
            continue
        qty = min(abs(app_qty), abs(acct_qty))
        if option_past_close(sym):
            # The contract's last session is over: it can't be traded and expires at the
            # broker. Never send an order. In the expiry window that is expected (a QQQ
            # spread held to expiry, from 16:00 until its booking); after it, fail closed.
            if _in_expiry_window(sym) and qty == abs(app_qty):
                expired[sym] = app_qty
            else:
                failures.append(f"{sym} x{abs(app_qty)} (past the close, not booked by the "
                                f"broker's expiry activities; nothing sent)")
            continue
        if qty < abs(app_qty):
            failures.append(f"{sym}: account holds {abs(acct_qty)} of the app's "
                            f"{abs(app_qty)}")
        side = "sell" if app_qty > 0 else "buy"
        option = ap.get("asset_class") == "us_option" or bool(_OCC.match(sym.upper()))
        if is_guarded_option(sym):
            guarded_jobs.append((sym, qty, side))
            continue
        if sym == "QQQ" and not option:
            try:      # every DB step guarded: one failure must not stop the other positions
                delivered = await kill_share_close.has_delivered_lot()
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{sym} x{abs(app_qty)} (delivered-lot check failed: {exc}; "
                                f"nothing sent)")
                continue
            if delivered:
                # One sender at a time for the delivered lot: the open's pending close
                # (kill_share_close.execute_pending) holds the same lock.
                async with kill_share_close.lock():
                    await _close_delivered_lot(sym, app_qty, qty, side, failures=failures,
                                               deferred=deferred, closed=closed,
                                               sent_syms=sent_syms, stock_orders=stock_orders)
                continue
        try:
            ref = await record_intent("", sym[:16], "exit_long" if app_qty > 0 else "exit_short",
                                      qty)
            out = await _transmit(
                _market_body(sym, qty, side, f"{side}_to_close" if option else None),
                ref, f"FLATTEN {side.upper()} {sym}")
        except Exception as exc:  # noqa: BLE001 — must attempt every position
            logger.error("Flatten failed for %s: %r", sym, exc)
            failures.append(f"{sym} x{qty} ({exc})")
            continue
        if out["transmitted"]:
            logger.warning("[FLATTEN-LIVE] %s %s x%d (ref %s)", side.upper(), sym, qty, ref)
            closed.append(f"{sym} x{qty}")
            sent_syms.add(sym)
            if not option and out.get("order_id"):
                stock_orders[sym] = out["order_id"]
        else:
            failures.append(f"{sym} x{qty} ({out.get('detail')})")

    # Spread legs: no market orders (and no IOC). Shorts concurrently, then longs,
    # each group bounded, so the emergency stop stays prompt.
    for close_side in ("buy", "sell"):
        group = []
        for sym, qty, side in guarded_jobs:
            if side != close_side:
                continue
            if side == "sell" and _protection_group(sym) in open_shorts.values():
                failures.append(f"{sym} x{qty} (held: a short leg is still open)")
                continue
            group.append((sym, qty, side))
        if not group:
            continue
        deadline = time.monotonic() + _IDX_GROUP_WAIT
        sent_syms.update(sym for sym, _, _ in group)
        results = await asyncio.gather(*[_close_guarded_leg(sym, qty, side, deadline)
                                         for sym, qty, side in group],
                                       return_exceptions=True)
        for (sym, qty, side), res in zip(group, results):
            if isinstance(res, BaseException):
                failures.append(f"{sym} x{qty} ({res!r})")
                continue
            if res["filled"]:
                closed.append(f"{sym} x{res['filled']}")
            if side == "buy" and not res["left"] and qty == abs(app_net.get(sym, 0)):
                # closed only if ALL the app's short was bought back (a job capped by a
                # lagging account read leaves the rest open)
                open_shorts.pop(sym)
            if res["settle"] and res["left"]:
                settle_left[sym] = res["left"]
            elif res["left"]:
                failures.append(f"{sym} x{res['left']} not closed ({res['error']})")

    remaining = app_net
    if closed:
        deadline = time.monotonic() + _FLATTEN_WAIT
        while True:
            try:
                remaining, poll_error = await app_net_positions(), None
            except _LOOKUP_ERRORS as exc:
                poll_error = exc        # keep the last known `remaining`
            unsettled = {k for k in remaining
                         if k not in settle_left and k not in awaiting and k not in expired}
            if (poll_error is None and not unsettled) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(_FLATTEN_STEP)
        if poll_error is not None:
            failures.append(f"position check failed ({poll_error})")

    remaining = {k: v for k, v in remaining.items()
                 if k not in awaiting and k not in expired and k not in deferred}
    if expired:
        note += f"{_past_close_label(expired)}: {_fmt(expired)} (past the close, nothing sent); "
    if deferred:
        from app.engine.kill_share_close import PENDING
        note += (f"{PENDING}: {_fmt(deferred)} (delivered shares; the pending close sends "
                 f"what the account still holds from the open, or a kill share order or "
                 f"Alpaca's liquidation is already working; nothing sent now); ")
    for sym, left in settle_left.items():     # worthless long wings: not a failure
        if remaining.get(sym, 0) > 0:
            remaining = {k: v for k, v in remaining.items() if k != sym}
    settle_note = (f"left to settle (no bid): {_fmt(settle_left)}; " if settle_left else "")
    note = note + settle_note
    if remaining or failures:
        parts = []
        if remaining:
            states = await _stock_order_states(stock_orders, remaining)
            sent = any(k in sent_syms for k in remaining)
            parts.append(f"still open: {_fmt(remaining)} ({states or ('orders may be queued until market open' if sent else 'no order sent')})")
        if failures:
            parts.append(f"failures: {', '.join(failures)}")
        raise RuntimeError(f"Flatten incomplete: {note}closed {len(closed)}/{len(app_net)} "
                           f"[{', '.join(closed) or 'none'}]; {'; '.join(parts)}")
    if not app_net or (not closed and app_net.keys() <= expired.keys()):
        return f"{note}No open positions."
    if not closed and app_net.keys() <= expired.keys() | deferred.keys():
        return f"{note}Nothing else to close now."
    return f"{note}Flattened {len(closed)} position(s): {', '.join(closed)}"
