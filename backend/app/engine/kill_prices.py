"""Book the real exit prices of a killed QQQ day from Alpaca's own fills.

The kill switch closes a leg's record without a price: its market orders are not the
strategy's own. This reads those orders back, matched by order id, and books each leg's
price, fee estimate and P&L, then the day's. Until then every view says "price unknown"
(``services/unpriced``).

* Only the kill's orders count: an app order written by the kill (an ``order_intents`` row
  with no strategy) whose id Alpaca confirms, closing that leg after its entry. A day that
  was never killed has none, so it is never touched.
* A leg is booked only when those fills, plus what Alpaca liquidated itself and nobody
  booked yet, add up to exactly what the record still held. Both legs, or none: never half
  a spread. Anything else stays unknown and is alerted once from the next day on.
* Read-only at Alpaca, one database transaction, and safe to run twice: a booked leg has a
  price and is no longer looked at. Retried with every re-check until it can be booked.
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import (OrderIntent, QqqSpreadSession, StrategyFeeActual, StrategyState,
                           TradeRecord)

logger = logging.getLogger("trading.kill_prices")

KEY = "qqq_credit_spread"
SIDES = {"sell": ("short", "buy"), "buy": ("long", "sell")}     # record side: role, closing side


def _at(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


async def _waiting(db) -> list[tuple[QqqSpreadSession, dict[str, TradeRecord]]]:
    """Days with both leg records closed and at least one without its price. Today's day of
    a strategy that isn't stopped is its worker's."""
    from app.broker.ledger import _now
    from app.engine.manager import engine_manager
    from app.services.strategy_summary import today_et
    state = await db.get(StrategyState, KEY)
    busy = engine_manager.is_running(KEY) or state is None or state.status != "stopped"
    today = today_et(_now())
    out = []
    for row in (await db.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == KEY, QqqSpreadSession.status.in_(
                ("open", "closing", "closed", "error", "settled", "shares_open"))))).scalars():
        data = row.data or {}
        ids = data.get("trade_ids") or {}
        if (set(ids) != set(SIDES) or data.get("close_unsettled") or data.get("close_blocked")
                or (busy and row.session_date >= today)):
            continue
        legs = {side: await db.get(TradeRecord, tid) for side, tid in ids.items()}
        if (all(t is not None and t.status == "closed" for t in legs.values())
                and any(t.exit_price is None for t in legs.values())):
            out.append((row, legs))
    return out


def _kill_fills(orders: list[dict], ids: set[str], leg: TradeRecord) -> list[dict]:
    from app.broker.alpaca_client import occ_unpadded
    entered = _utc(leg.entry_time)
    out = []
    for o in orders:
        when = _at(o.get("submitted_at") or o.get("created_at"))
        if (str(o.get("id")) in ids and o.get("order_class") != "mleg"
                and occ_unpadded(o.get("symbol") or "") == occ_unpadded(leg.symbol)
                and o.get("side") == SIDES[leg.side][1] and float(o.get("filled_qty") or 0) > 0
                and (entered is None or when is None or when >= entered)):
            out.append(o)
    return out


def _price(leg: TradeRecord, fills: list[dict], broker: dict | None, booked: dict) -> dict | None:
    """{"price", "gross", "qty", "at", "orders"} for exactly the contracts the record still held, or
    None while they can't all be accounted for."""
    from app.strategies.qqq_credit_spread.sweeps import sweep_price
    held = int(leg.quantity or 0)
    parts, ids, at = [], [], None
    for o in fills:
        if o.get("filled_avg_price") in (None, "") or not _at(o.get("filled_at") or o.get("updated_at")):
            return None                                 # filled, its price not out yet
        qty = int(float(o["filled_qty"]))
        parts.append((qty, float(o["filled_avg_price"])))
        ids.append(str(o["id"]))
        when = _at(o.get("filled_at") or o.get("updated_at"))
        at = when if at is None else max(at, when)
    killed = sum(q for q, _ in parts)
    swept = 0
    if broker:
        role = SIDES[leg.side][0]
        closed = broker["qty"] if leg.side == "sell" else -broker["qty"]
        swept = max(0, closed - int(booked.get("qty") or 0))
        if swept:
            parts.append((swept, sweep_price(broker, booked, role)))
            when = _at(broker["filled_at"])
            at = when if at is None else max(at, when or at)
    if held <= 0 or killed + swept != held or at is None:
        return None
    paid = sum(q * p for q, p in parts)              # exact: the average is rounded
    sign = 1 if leg.side == "sell" else -1
    return {"price": round(paid / held, 4), "qty": held, "at": at, "orders": ids,
            "gross": round(sign * ((leg.entry_price or 0) * held - paid) * 100, 2)}


async def book_kill_prices() -> int:
    """One pass; returns how many days were booked. Raises when Alpaca can't be read."""
    from app.broker import alpaca_client as ac
    from app.broker.ledger import app_orders, broker_expiration_fills
    async with session_scope() as db:
        waiting = {row.id: {t.symbol for t in legs.values()} for row, legs in await _waiting(db)}
        ids = {str(i) for i in (await db.execute(select(OrderIntent.perm_id).where(
            OrderIntent.strategy_key == "", OrderIntent.perm_id.is_not(None)))).scalars()}
    if not waiting or not ids or not ac.configured():
        return 0
    orders = [o for o in await app_orders("all", copy=False) if str(o.get("id")) in ids]
    broker = await broker_expiration_fills(set().union(*waiting.values()))
    done, stuck = [], []
    async with session_scope() as db:
        for row, legs in await _waiting(db):             # re-read: booked or started meanwhile
            if row.id not in waiting:
                continue
            fills = {side: _kill_fills(orders, ids, t) for side, t in legs.items()}
            if not any(fills.values()):
                continue                                 # this day was never killed
            swept = (row.data or {}).get("broker_liquidation") or {}
            found = {side: _price(t, fills[side], broker.get(ac.occ_unpadded(t.symbol)), swept)
                     for side, t in legs.items() if t.exit_price is None}
            if any(f is None for f in found.values()):
                stuck.append((row.id, row.session_date))
                continue
            done.append(await _book(db, row, legs, found))
    for message in done:
        await _say(message)
    await _alert_stuck(stuck)
    return len(done)


async def _book(db, row: QqqSpreadSession, legs: dict[str, TradeRecord],
                found: dict[str, dict]) -> str:
    from app.strategies.qqq_credit_spread.expiry import FEE_PER_CONTRACT
    from app.strategies.qqq_credit_spread.store import _finish_leg, _original, row_fee
    data = copy.deepcopy(row.data or {})
    originals = data.get("leg_quantity")
    new_fees = 0.0
    for side, f in found.items():
        t = legs[side]
        original = _original(originals, t.id)
        fee = row_fee(FEE_PER_CONTRACT, f["qty"], t.pnl is not None, original, final_fill=True)
        _finish_leg(t, f["price"], f["gross"], f["at"], original, fee)
        new_fees += round(FEE_PER_CONTRACT * f["qty"], 2)
    data["fees"] = round(float(data.get("fees") or 0.0) + new_fees, 2)
    data["fees_status"] = "estimated"
    data["open_qty"] = 0
    data.pop("pnl_unknown", None)
    data["kill_close"] = {SIDES[side][0]: {"qty": f["qty"], "price": f["price"],
                                           "at": f["at"].isoformat(), "order_ids": f["orders"]}
                          for side, f in found.items()}
    text = " and ".join(f"{SIDES[side][0]} {'bought back' if side == 'sell' else 'sold'} at "
                        f"{f['price']:.2f}" for side, f in found.items())
    if row.status == "shares_open":
        # The delivered shares are still held: their own booking adds up the day.
        row.data = data
        return f"QQQ spread {row.session_date}: closed by the kill switch, {text}"
    total = sum(t.pnl for t in legs.values())
    lot_id = (data.get("expiry") or {}).get("stock_trade_id")
    lot = await db.get(TradeRecord, lot_id) if lot_id else None
    if lot is not None:
        total += lot.pnl or 0.0
    row.realized_pnl = round(total, 2)
    if row.status in ("open", "closing", "error"):
        row.status = "closed"
    row.reason = f"closed by the kill switch: {text}; P&L ${row.realized_pnl:+,.2f}"
    row.data = data
    # The day's fee true-up compares Alpaca's real fees with the estimate inside the P&L.
    actual = (await db.execute(select(StrategyFeeActual).where(
        StrategyFeeActual.strategy_key == KEY,
        StrategyFeeActual.day == row.session_date))).scalars().first()
    if actual is not None:
        actual.estimated = data["fees"]
    return f"QQQ spread {row.session_date}: {row.reason}"


async def _say(message: str) -> None:
    logger.warning(message)
    try:
        from app.services.journal import log_event
        await log_event(message, category="trade", strategy_key=KEY)
    except Exception:  # noqa: BLE001
        logger.exception("journal write failed")


async def _alert_stuck(days: list[tuple]) -> None:
    from app.broker.ledger import _now
    from app.services.strategy_summary import today_et
    from app.strategies.qqq_credit_spread.expiry import _alert_once
    for sid, day in days:
        if day < today_et(_now()):
            await _alert_once({"id": sid, "session_date": day},
                              "the kill switch's fills don't add up to the contracts it closed; "
                              "the day's price stays unknown until they do, or book it by hand",
                              key="kill-prices")
