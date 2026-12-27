"""Close the trade records a Kill left open, once Alpaca's fills prove the leg gone.

The kill switch keeps a QQQ leg's record open while Alpaca may still hold it
(``worker.close_open_trades``). Its closing order can fill after that, when no worker is
running to notice (the kill stopped the strategy). This read-only re-check closes such a
record from the +60 s follow-up, the five-minute expiry pass and startup recovery, so it
survives a restart. As at the kill itself the exit price and P&L stay unknown.

It never sends or cancels an order, and leaves alone:
* today's records of a strategy that is not "stopped", or whose worker runs: it books its
  own closes (an earlier day's are re-checked whatever the strategy does now);
* a day with a close of the strategy's own still to be booked at its fill price;
* a day Alpaca liquidated itself, which the expiry reconciler books at Alpaca's price -
  unless the kill closed any part of it (``_kill_closed_part``): the reconciler can't book
  a day with an unknown price in it, so nothing would ever close those records;
* a leg the kill closed only in part, until its contracts have expired, the expiry booking
  has alerted that it can't book the day, and the account no longer lists the leg: the
  record then closes with its own alert, instead of staying open for good;
* everything, when Alpaca can't be read, and any leg whose own entry fill is missing from
  the order history it returned (an empty or partial reply is never proof of "flat").

Each close is alerted and journaled once: the price is unknown, so the day's P&L is too.
"""
from __future__ import annotations

import asyncio
import logging
import weakref
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import QqqSpreadSession, StrategyState, TradeRecord

logger = logging.getLogger("trading.kill_records")
_locks = weakref.WeakKeyDictionary()        # one per event loop: one re-check at a time
_running: set[asyncio.Task] = set()


async def _expired_unbookable(db, account: dict | None) -> set[int]:
    """Leg records past the morning after their expiry, on a day the expiry booking gave up
    on (alerted), that the account (``account``: its positions) no longer lists."""
    from app.broker.alpaca_client import occ_unpadded
    from app.broker.ledger import _now, parse_occ_expiry
    from app.strategies.qqq_credit_spread.expiry import _awaiting_deadline
    out: set[int] = set()
    if account is None:
        return out
    for data in (await db.execute(select(QqqSpreadSession.data).where(
            QqqSpreadSession.status.in_(("open", "closing", "expiry_pending", "error"))
            ))).scalars():
        if not (data or {}).get("expiry_alerts"):
            continue
        for tid in (data.get("trade_ids") or {}).values():
            r = await db.get(TradeRecord, tid) if tid else None
            exp = parse_occ_expiry(r.symbol) if r is not None else None
            until = _awaiting_deadline(exp) if exp else None
            if until and _now() >= until and occ_unpadded(r.symbol) not in account:
                out.add(r.id)
    return out


async def _kill_closed_part(db, own: dict[str, int]) -> set[int]:
    """Leg records of a day the kill closed any part of, at an unknown price: the other
    leg's record is closed without an exit price, or the app's own fills (``own``: the
    ledger without Alpaca's closes) leave less than the record shows. The record already
    leaves out what the runner booked from Alpaca's liquidation; ``own`` doesn't."""
    from app.broker.alpaca_client import occ_unpadded
    out: set[int] = set()
    for data in (await db.execute(select(QqqSpreadSession.data).where(
            QqqSpreadSession.status.in_(("entering", "open", "closing", "expiry_pending",
                                         "error"))))).scalars():
        ids = {tid for tid in ((data or {}).get("trade_ids") or {}).values() if tid}
        rows = [r for tid in ids if (r := await db.get(TradeRecord, tid)) is not None]
        booked = int(((data or {}).get("broker_liquidation") or {}).get("qty") or 0)
        if any(r.status == "closed" and r.exit_price is None for r in rows):
            out |= ids
        out |= {r.id for r in rows if r.status == "open"
                and abs(own.get(occ_unpadded(r.symbol), 0)) < int(r.quantity or 0) + booked}
    return out


async def _traded_symbols() -> set[str]:
    """Every symbol with a fill in the app's own orders, as Alpaca returned them."""
    from app.broker.alpaca_client import occ_unpadded
    from app.broker.ledger import app_orders
    return {occ_unpadded(leg.get("symbol") or "") for o in await app_orders("all", copy=False)
            for leg in [o, *(o.get("legs") or [])] if float(leg.get("filled_qty") or 0) > 0}


async def unproven_legs() -> set[str]:
    """Open transmitted option legs the order history doesn't show at all: a ledger without
    their entry can't prove them closed. Raises when Alpaca can't be read."""
    from app.broker.alpaca_client import occ_unpadded
    from app.broker.ledger import parse_occ_expiry
    async with session_scope() as db:
        rows = (await db.execute(select(TradeRecord.symbol).where(
            TradeRecord.status == "open", TradeRecord.transmitted.is_(True)))).scalars().all()
    legs = {occ_unpadded(s) for s in rows if parse_occ_expiry(s or "")}
    return legs - await _traded_symbols() if legs else set()


async def _candidates(db) -> list[TradeRecord]:
    from app.broker.ledger import parse_occ_expiry
    from app.broker.orders import is_guarded_option
    from app.broker.ledger import _now
    from app.engine.manager import engine_manager
    from app.services.strategy_summary import et_date, today_et
    stopped = {key for key in (await db.execute(select(StrategyState.key).where(
        StrategyState.status == "stopped"))).scalars() if not engine_manager.is_running(key)}
    unbooked = {tid for data in (await db.execute(select(QqqSpreadSession.data).where(
        QqqSpreadSession.status.in_(("entering", "open", "closing"))))).scalars()
        if (data or {}).get("close_unsettled") or (data or {}).get("close_blocked")
        for tid in (data.get("trade_ids") or {}).values()}
    rows = (await db.execute(select(TradeRecord).where(
        TradeRecord.status == "open", TradeRecord.transmitted.is_(True)))).scalars().all()
    today = today_et(_now())
    return [r for r in rows if r.id not in unbooked
            and (r.strategy_key in stopped or (r.entry_time and et_date(r.entry_time) < today))
            and parse_occ_expiry(r.symbol) and not is_guarded_option(r.symbol)]


async def close_flat_records() -> list[int]:
    """One pass; returns the ids of the records it closed."""
    from app.broker import alpaca_client as ac
    from app.broker.ledger import (account_positions, app_net_positions, app_open_orders,
                                   option_past_close)
    async with session_scope() as db:
        rows = await _candidates(db)
        waiting = {r.id for r in rows}
        expired = any(option_past_close(r.symbol) for r in rows)
    if not waiting or not ac.configured():
        return []
    try:
        traded = await _traded_symbols()
        own = await app_net_positions(apply_broker_closes=False)
        held_now = set(await app_net_positions())        # minus what Alpaca itself closed
        working = {ac.occ_unpadded(leg.get("symbol") or "")
                   for order in (await app_open_orders())[0]
                   for leg in [order, *(order.get("legs") or [])]}
        account = await account_positions() if expired else None
    except Exception as exc:  # noqa: BLE001 - unreadable: keep them open, retried next pass
        logger.warning("Kill records re-check: Alpaca can't be read (%s)", type(exc).__name__)
        return []
    closed = []
    async with session_scope() as db:      # re-checked: a Start may have come in between
        for _ in range(2):                 # closing one leg can release the day's other one
            killed = await _kill_closed_part(db, own)
            gone = killed & await _expired_unbookable(db, account)
            for r in await _candidates(db):
                still = (held_now if r.id in killed else set(own)) | working
                sym = ac.occ_unpadded(r.symbol)
                if r.id in waiting and sym in traded and (
                        sym not in still or (r.id in gone and sym not in working)):
                    r.status, r.exit_time = "closed", datetime.now(timezone.utc)
                    closed.append(r.id)
            await db.flush()
    if closed:
        logger.warning("Closed %d trade record(s) the kill switch had left open, no longer "
                       "held at Alpaca", len(closed))
    return closed


async def recheck() -> int:
    """Close what is proven gone, then book the kill's real prices. What closed here and has
    no price even then is alerted once. Returns the closed count."""
    async with _locks.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
        return await _recheck()


async def recheck_within(seconds: float) -> int:
    """``recheck`` for the kill's reply: wait that long, then let it finish by itself. It is
    never cancelled: records it has closed always get their price or their alert."""
    task = asyncio.get_running_loop().create_task(recheck())
    _running.add(task)
    task.add_done_callback(_finished)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if not done:
        logger.warning("Kill records re-check still running after %.0f s; it goes on", seconds)
        return 0
    return 0 if task.cancelled() or task.exception() else task.result()


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("Kill records re-check failed", exc_info=task.exception())


async def _recheck() -> int:
    closed = await close_flat_records()
    from app.engine.kill_prices import book_kill_prices
    try:
        await book_kill_prices()
    except Exception as exc:  # noqa: BLE001 - unreadable: retried with the next re-check
        logger.warning("Kill prices not read (%s); retried", type(exc).__name__)
    if closed:
        async with session_scope() as db:
            rows = [await db.get(TradeRecord, i) for i in closed]
            unknown = [r.symbol for r in rows if r is not None and r.exit_price is None]
        if unknown:
            from app.engine.kill_followup import _alert_soon
            message = (f"After the kill switch: {', '.join(unknown)} no longer held at Alpaca. "
                       f"Exit price unknown until the app can book it from Alpaca's fills: until "
                       f"then the Journal says so and leaves the trade out of its totals. Check "
                       f"Alpaca for an assignment or delivery.")
            logger.warning(message)
            _alert_soon(message, {"symbols": unknown, "price": "unknown"})
    return len(closed)


async def shutdown() -> None:
    """App shutdown: give a re-check still running a moment to finish (it only reads at
    Alpaca), then cancel it; the next start repeats it."""
    tasks = {t for t in _running if not t.done()
             and t.get_loop() is asyncio.get_running_loop()}
    if tasks:
        _, late = await asyncio.wait(tasks, timeout=5.0)
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=5.0)
