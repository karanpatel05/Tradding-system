"""Per-strategy async worker.

Each active strategy runs one ``run_strategy`` coroutine, registered under
:data:`engine_manager` so it can be started/stopped/killed independently.

A strategy with ``run_live`` (the XSP iron fly, the QQQ credit spread) owns its whole
loop. Any other ready strategy falls back to the generic scan/select/record loop.

The module also holds the kill switch (:func:`close_open_trades`) and the risk read
(:func:`risk_snapshot_from_db`).

Cancellation (stop / kill switch) propagates as ``CancelledError`` — we let it
bubble so the engine manager records a clean cancel.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.broker.status import is_ready_cached as broker_ready
from app.config import get_settings
from app.db.base import session_scope
from app.db.models import StrategyState, TradeRecord
from app.services.journal import log_event
from app.strategies.base import BaseStrategy

logger = logging.getLogger("trading.worker")
settings = get_settings()


def _trading_allowed() -> bool:
    """Workers act only when the broker probe confirms readiness."""
    return broker_ready()


async def run_strategy(strategy: BaseStrategy) -> None:
    # Self-scheduling strategies (the XSP iron fly, the QQQ credit spread) own their
    # whole loop. Checked FIRST so the generic fallback never calls their (empty) scan
    # every minute.
    if hasattr(strategy, "run_live"):
        await strategy.run_live()
        return
    await _run_generic(strategy)


# ============================ generic loop ===============================
async def _run_generic(strategy: BaseStrategy) -> None:
    from app.engine.universe import get_universe

    await log_event("Worker started", category="action", strategy_key=strategy.key)
    try:
        while True:
            if not _trading_allowed():
                await _set_status(strategy.key, "paused")
                await asyncio.sleep(settings.scan_interval_seconds)
                continue
            await _set_status(strategy.key, "scanning")
            try:
                best = await strategy.select_best(await get_universe())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("Scan failed for %s", strategy.key)
                await log_event(f"Scan error: {exc!r}", level="error",
                                category="decision", strategy_key=strategy.key)
                best = None

            if best is not None:
                await _set_selected(strategy.key, best.symbol)
                await log_event(
                    f"Selected {best.symbol} (score={best.score:.3f})",
                    category="decision", strategy_key=strategy.key, symbol=best.symbol,
                    data={"score": best.score, "reason": best.reason, "metrics": best.metrics},
                )
            else:
                await log_event("No qualifying candidate this scan",
                                category="decision", strategy_key=strategy.key)

            await _set_status(strategy.key, "active")
            await asyncio.sleep(settings.scan_interval_seconds)
    except asyncio.CancelledError:
        await log_event("Worker cancelled", category="action", strategy_key=strategy.key)
        raise


# ============================ helpers ====================================
def _dt(ms: int | None):
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _et_date(dt):
    """ET date of a (possibly naive) datetime. SQLite returns naive datetimes;
    treat those as UTC (how they were stored)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("America/New_York")).date()


async def load_open_state(strategy_key: str) -> tuple[list[dict], int, float]:
    """The DB→risk-state read shared by worker restart-reconstruction and the
    ``/risk`` endpoint, so the snapshot the endpoint reports is exactly what the
    worker's in-memory engine holds. Returns:

    * ``open_rows`` — one dict per OPEN trade (symbol/side/quantity/entry/stop/
      target/entry_ms/trade_id),
    * ``trades_today`` — count of trades whose entry is today (ET),
    * ``realized_today`` — summed P&L of trades closed today (ET)."""
    from sqlalchemy import select

    from app.db.models import TradeRecord

    today = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York")).date()
    open_rows: list[dict] = []
    trades_today = 0
    realized_today = 0.0

    async with session_scope() as session:
        rows = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == strategy_key)
        )).scalars().all()
        for t in rows:
            if _et_date(t.entry_time) == today:
                trades_today += 1
            if t.status == "closed":
                if _et_date(t.exit_time) == today and t.pnl is not None:
                    realized_today += t.pnl
                continue
            etime = t.entry_time
            if etime is not None and etime.tzinfo is None:
                etime = etime.replace(tzinfo=timezone.utc)
            entry = t.entry_price or 0.0
            open_rows.append({
                "symbol": t.symbol,
                "side": "long" if t.side == "buy" else "short",
                "quantity": int(t.quantity or 0),
                "entry_price": entry,
                "stop": t.stop if t.stop is not None else entry,
                "target": t.target if t.target is not None else entry,
                "entry_ms": int(etime.timestamp() * 1000) if etime else None,
                "trade_id": t.id,
                "broker_order_id": t.broker_order_id,
            })
    return open_rows, trades_today, realized_today


async def risk_snapshot_from_db(strategy_key: str, equity: float, limits) -> dict:
    """Reconstruct the strategy's risk-engine snapshot from the DB — used by the
    ``/risk`` endpoint (the live engine is worker-local). Mirrors the worker's
    reconstruction so the numbers match what the running worker holds."""
    from app.engine.risk import RiskEngine

    rows, trades_today, realized_today = await load_open_state(strategy_key)
    engine = RiskEngine(equity, limits)
    for r in rows:
        engine.register_open(r["symbol"], r["quantity"], r["entry_price"], r["stop"],
                             count_trade=False)
    engine.seed_day(trades_today=trades_today, realized_today=realized_today)
    return engine.snapshot()


async def _open_trade(strategy_key: str, symbol: str, side: str, qty: int,
                      entry_price: float, entry_ms: int | None,
                      stop: float | None = None, target: float | None = None,
                      broker_order_id: str | None = None,
                      transmitted: bool = False) -> int:
    async with session_scope() as session:
        tr = TradeRecord(
            strategy_key=strategy_key, symbol=symbol,
            side="buy" if side == "long" else "sell",
            quantity=qty, entry_price=entry_price, entry_time=_dt(entry_ms),
            stop=stop, target=target, status="open", broker_order_id=broker_order_id,
            transmitted=transmitted,
        )
        session.add(tr)
        await session.flush()
        return tr.id


async def close_open_trades(reason: str = "kill_switch", *,
                            keep_index_symbols: set[str] | None = frozenset(),
                            ledger_held: set[str] | None = None) -> int:
    """Mark every open TradeRecord closed and return how many were closed.

    Used by the kill switch. The dashboard's Open Positions view reads open
    TradeRecords (see ``_strategy_positions_snapshot``), so cancelling workers and
    flattening the broker is not enough — without this the ledger stays "open" and
    the dashboard keeps showing stale positions (guaranteed in paper mode, where
    there is no broker position to clear at all).

    A force-flatten captures no real fill price, so ``exit_price``/``pnl``/
    ``return_pct`` are left None (honest "unknown") rather than booking a
    fabricated $0 — the calendar P&L aggregation skips pnl-None trades. Only
    ``exit_time``/``status`` are stamped so the trade leaves the open set.
    Idempotent: returns 0 when the ledger is already flat.

    ``keep_index_symbols``: transmitted SPY and cash-settled index-option legs whose
    OCC symbol is in this set are left OPEN, because Alpaca still holds them (their
    marketable-limit close didn't fill); None = the broker couldn't be read, so every
    transmitted guarded option leg stays open.

    A transmitted PHYSICALLY settled option leg (QQQ) that the app ledger still holds or
    has an order working for (``ledger_held``; None = unknown, keep it) also stays OPEN, at
    any time of day: its close was refused, hasn't filled, or was never sent (past the
    close, ADR-0022), so Alpaca may still hold it. A later fill closes the record
    (``kill_records.close_flat_records``); a leg held to expiry is booked by the expiry
    reconciler, which needs the open records. A leg the kill closed in full (no longer in
    the ledger) is closed here as before.

    The delivered-share lot of a QQQ ``shares_open`` session (``data.expiry.stock_trade_id``)
    also stays OPEN: the kill switch sells those shares at market (the user's one exception
    to "the app never trades shares") and the QQQ expiry booking closes the lot from that
    sale's fills, with its real P&L (ADR-0022 section 8).
    """
    from sqlalchemy import select

    from app.db.models import QqqSpreadSession

    now = datetime.now(timezone.utc)
    async with session_scope() as session:
        rows = (await session.execute(
            select(TradeRecord).where(TradeRecord.status == "open")
        )).scalars().all()
        held_lots = {((data or {}).get("expiry") or {}).get("stock_trade_id")
                     for data in (await session.execute(select(QqqSpreadSession.data).where(
                         QqqSpreadSession.status == "shares_open"))).scalars()}
        from app.broker.ledger import option_expired, option_past_close, parse_occ_expiry
        from app.broker.orders import is_guarded_option
        kept = 0
        for tr in rows:
            if tr.transmitted and is_guarded_option(tr.symbol or "") and (
                    keep_index_symbols is None
                    or tr.symbol.replace(" ", "") in keep_index_symbols):
                kept += 1
                continue
            sym = tr.symbol or ""
            # Physically settled only (option_expired = a cash-settled index leg past its
            # close, which its own runner books at the settlement value, e.g. XSP). The
            # guarded roots before their close are decided above.
            if (tr.transmitted and parse_occ_expiry(sym) and not option_expired(sym)
                    and (option_past_close(sym) or not is_guarded_option(sym))
                    and (ledger_held is None or sym.replace(" ", "") in ledger_held)) \
                    or tr.id in held_lots:
                kept += 1
                continue
            tr.status = "closed"
            tr.exit_time = now
    n = len(rows) - kept
    if n:
        logger.warning("Kill switch closed %d open trade record(s) [%s]", n, reason)
    if kept:
        logger.error("Kill switch left %d record(s) OPEN: still held at "
                     "Alpaca, an order still working, unreadable, awaiting expiry booking, or a "
                     "delivered QQQ share lot left for its booking [%s]",
                     kept, reason)
    return n


async def _set_status(key: str, status: str) -> None:
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        if st:
            st.status = status


async def _set_selected(key: str, symbol: str) -> None:
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        if st:
            st.selected_symbol = symbol
