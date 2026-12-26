"""Close the trade records a Kill left open, once Alpaca's fills prove the leg gone.

The kill switch keeps a QQQ leg's record open while Alpaca may still hold it
(``worker.close_open_trades``). Its closing order can fill after that, when no worker is
running to notice (the kill stopped the strategy). This read-only re-check closes such a
record from the +60 s follow-up, the five-minute expiry pass and startup recovery, so it
survives a restart. As at the kill itself the exit price and P&L stay unknown.

It never sends or cancels an order, and leaves alone:
* a strategy that is not "stopped", or whose worker runs: it books its own closes;
* a day with a close of the strategy's own still to be booked at its fill price;
* a leg Alpaca liquidated itself, which the expiry reconciler books at Alpaca's price,
  unless the kill already closed the day's other leg at an unknown price: the reconciler
  can't book half a spread, so nothing would ever close that record;
* everything, when Alpaca can't be read.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import QqqSpreadSession, StrategyState, TradeRecord

logger = logging.getLogger("trading.kill_records")


async def _half_closed(db) -> set[int]:
    """Leg records whose day has the other leg closed with no price (the kill's own close)."""
    out: set[int] = set()
    for data in (await db.execute(select(QqqSpreadSession.data).where(
            QqqSpreadSession.status.in_(("entering", "open", "closing", "expiry_pending",
                                         "error"))))).scalars():
        ids = {tid for tid in ((data or {}).get("trade_ids") or {}).values() if tid}
        rows = [await db.get(TradeRecord, tid) for tid in ids]
        if any(r is not None and r.status == "closed" and r.pnl is None for r in rows):
            out |= ids
    return out


async def _candidates(db) -> list[TradeRecord]:
    from app.broker.ledger import parse_occ_expiry
    from app.broker.orders import is_guarded_option
    from app.engine.manager import engine_manager
    stopped = {key for key in (await db.execute(select(StrategyState.key).where(
        StrategyState.status == "stopped"))).scalars() if not engine_manager.is_running(key)}
    unbooked = {tid for data in (await db.execute(select(QqqSpreadSession.data).where(
        QqqSpreadSession.status.in_(("entering", "open", "closing"))))).scalars()
        if (data or {}).get("close_unsettled") or (data or {}).get("close_blocked")
        for tid in (data.get("trade_ids") or {}).values()}
    rows = (await db.execute(select(TradeRecord).where(
        TradeRecord.status == "open", TradeRecord.transmitted.is_(True)))).scalars().all()
    return [r for r in rows if r.strategy_key in stopped and r.id not in unbooked
            and parse_occ_expiry(r.symbol) and not is_guarded_option(r.symbol)]


async def close_flat_records() -> int:
    """One pass; returns how many records were closed."""
    from app.broker import alpaca_client as ac
    from app.broker.ledger import app_net_positions, app_open_orders
    async with session_scope() as db:
        waiting = {r.id for r in await _candidates(db)}
    if not waiting or not ac.configured():
        return 0
    try:
        held = set(await app_net_positions(apply_broker_closes=False))
        held_now = set(await app_net_positions())        # minus what Alpaca itself closed
        working = {ac.occ_unpadded(leg.get("symbol") or "")
                   for order in (await app_open_orders())[0]
                   for leg in [order, *(order.get("legs") or [])]}
    except Exception as exc:  # noqa: BLE001 - unreadable: keep them open, retried next pass
        logger.warning("Kill records re-check: Alpaca can't be read (%s)", type(exc).__name__)
        return 0
    closed = []
    async with session_scope() as db:      # re-checked: a Start may have come in between
        half = await _half_closed(db)
        for r in await _candidates(db):
            still = (held_now if r.id in half else held) | working
            if r.id in waiting and ac.occ_unpadded(r.symbol) not in still:
                r.status, r.exit_time = "closed", datetime.now(timezone.utc)
                closed.append(r.symbol)
    if closed:
        logger.warning("Closed %d trade record(s) the kill switch had left open, flat at "
                       "Alpaca (exit price unknown): %s", len(closed), ", ".join(closed))
    return len(closed)
