"""Alpaca-backed account views (app-owned positions/orders only), normalized to the shapes
the dashboard/kill-switch already consume. Reads never raise: they degrade to None or {}
and the caller/UI handles absence. ``positions`` says when it couldn't read, so an empty
list always means "read, and nothing is held"."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.broker import alpaca_client as ac
from app.broker.alpaca_client import AlpacaError
from app.broker.ledger import account_positions, app_net_positions, app_open_orders

logger = logging.getLogger("trading.broker.account")


@dataclass
class NormalizedPosition:
    symbol: str
    quantity: int
    quantity_direction: str   # "Long" | "Short" | "Flat"
    instrument_type: str      # "Equity" | "Equity Option"
    avg_price: float
    account: str


@dataclass
class PositionsRead:
    """``positions`` is None when Alpaca couldn't be read: unknown, not flat. ``note``: why,
    or what was left out of the list; None when there is nothing to say."""
    positions: list[NormalizedPosition] | None
    note: str | None = None


UNREAD = "Alpaca could not be read, so what is held there is not known."


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mask(number: str | None) -> str:
    return f"••••{number[-4:]}" if number and len(number) > 4 else (number or "")


_ERRORS = (AlpacaError, httpx.HTTPError)


async def balances() -> dict:
    try:
        a = await ac.request("GET", "/v2/account")
    except _ERRORS:
        logger.warning("Alpaca balance fetch failed", exc_info=True)
        return {}
    if not isinstance(a, dict):
        return {}
    return {
        "net_liquidation": _f(a.get("equity")),
        "total_cash": _f(a.get("cash")),
        "buying_power": _f(a.get("buying_power")),
        "available_funds": _f(a.get("buying_power")),
        "gross_position_value": None,
        "unrealized_pnl": None,
        "realized_pnl": None,
        "init_margin": None,
        "maint_margin": None,
        "account": _mask(a.get("account_number")),
        "currency": "USD",
    }


async def positions() -> PositionsRead:
    """What the app's own fills hold, capped at what the account holds. When the app's
    ledger is empty the account isn't asked: "nothing" then means nothing of the app's."""
    try:
        ledger = await app_net_positions()
        if not ledger:
            return PositionsRead([])
        acct_pos = await account_positions()
    except _ERRORS:
        logger.warning("Alpaca positions fetch failed", exc_info=True)
        return PositionsRead(None, UNREAD)
    try:
        a = await ac.request("GET", "/v2/account")
    except _ERRORS:
        logger.warning("Alpaca account number unavailable for positions", exc_info=True)
        a = None
    account = _mask((a or {}).get("account_number")) if isinstance(a, dict) else ""
    out: list[NormalizedPosition] = []
    omitted: list[str] = []
    awaiting: dict[str, int] | None = None
    for sym, qty in sorted(ledger.items()):
        ap = acct_pos.get(sym) or {}
        acct_qty = ap.get("qty", 0)
        if acct_qty == 0 or (acct_qty > 0) != (qty > 0):
            if acct_qty == 0:
                if awaiting is None:          # looked up only when the account is flat
                    from app.strategies.qqq_credit_spread.expiry import awaiting_or_empty
                    awaiting = await awaiting_or_empty()
                if awaiting.get(sym) == qty:  # QQQ leg flat before its expiry posts
                    logger.info("%s: ledger %s, account flat: awaiting broker expiry "
                                "booking; omitted", sym, qty)
                    continue
            logger.warning("Ledger/account drift for %s: ledger %s vs account %s; omitted",
                           sym, qty, acct_qty)
            omitted.append(f"{sym} (app {qty:+d}, account {acct_qty:+d})")
            continue
        qty = (1 if qty > 0 else -1) * min(abs(qty), abs(acct_qty))
        opt = ap.get("asset_class") == "us_option"
        out.append(NormalizedPosition(
            symbol=sym, quantity=qty, quantity_direction="Long" if qty > 0 else "Short",
            instrument_type="Equity Option" if opt else "Equity",
            avg_price=float(ap.get("avg_entry_price") or 0.0), account=account))
    note = (f"Not shown, because the app's records and the Alpaca account differ: "
            f"{', '.join(omitted)}. Check Alpaca.") if omitted else None
    return PositionsRead(out, note)


async def live_orders() -> list[dict]:
    try:
        return (await app_open_orders())[0]
    except _ERRORS:
        logger.warning("Alpaca live-orders fetch failed", exc_info=True)
        return []


async def cancel_order(order_id: str) -> bool:
    try:
        _, owned = await app_open_orders()
        if order_id not in owned:
            logger.warning("Refusing to cancel non-app order %s", order_id)
            return False
        await ac.request("DELETE", f"/v2/orders/{order_id}", write=True)
        return True
    except (*_ERRORS, ac.PaperLockError):
        logger.warning("Cancel failed for order %s", order_id, exc_info=True)
        return False
