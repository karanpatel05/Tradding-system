"""Strategy routes.

Server-side enforcement of "Coming Soon": activation, capital allocation, and
trade-selection are rejected with 409 when a strategy is not ready. Hiding the
buttons in React is cosmetic — these checks are the real gate.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.auth.manager import session_manager
from app.config import get_settings
from app.db.base import session_scope
from app.db.models import StrategyState
from app.engine.manager import engine_manager
from app.services import backtest_reports, backtest_store
from app.services.journal import log_event
from app.strategies.registry import get_strategy, list_strategies

router = APIRouter(prefix="/api/strategies", tags=["strategies"])
logger = logging.getLogger("trading.strategies")


def _require_ready(key: str):
    """Return the strategy or raise 404/409. The 409 is the Coming-Soon gate."""
    strat = get_strategy(key)
    if strat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown strategy")
    if not strat.ready:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{strat.name} is Coming Soon — it cannot be activated, "
                   f"allocated capital, or selected to trade yet.",
        )
    return strat


def _require_in_app(key: str):
    """``_require_ready`` plus: refuse strategies that execute outside this app
    (409). Used for actions that only mean something for an in-app worker."""
    strat = _require_ready(key)
    if strat.archived:
        raise HTTPException(status_code=409, detail=strat.activation_block_reason())
    if strat.external_runner:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{strat.name} runs outside this app; "
                   f"{strat.activation_block_reason() or 'it is not controlled here.'}",
        )
    return strat


_EXTERNAL_BACKTEST_NOTE = ("Backtests for this strategy live with its external runner "
                           "(~/live_system_maintenance); this app has no spread backtest.")


async def _state(key: str) -> StrategyState | None:
    async with session_scope() as session:
        return await session.get(StrategyState, key)


def _conn_ready() -> bool:
    """True when the Tastytrade OAuth probe confirms readiness (trading-permitted)."""
    from app.broker.status import is_ready_cached
    return is_ready_cached()


def _market_open() -> tuple[dict, bool]:
    """(status dict, is_open) for the regular session; degrade to closed on error."""
    from app.services.market import get_market_status
    try:
        status = get_market_status()
        return status, bool(status.get("is_open"))
    except Exception:  # noqa: BLE001
        return {}, False


async def _closed_trades_since(days: int):
    """Closed trades that exited in the last `days` days (all strategies)."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from app.db.models import TradeRecord

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with session_scope() as session:
        return (await session.execute(
            select(TradeRecord).where(TradeRecord.status == "closed", TradeRecord.exit_time >= since)
        )).scalars().all()


async def _today_pnl(strat, today, recent) -> float | None:
    """Realized P&L today: the strategy's own session figure when it has one, else
    its closed ledger trades that exited today (New York date)."""
    from app.services.strategy_summary import session_pnl

    if strat.key == "spy_iron_fly":
        from app.services.strategy_positions import holdings
        return (await holdings(strat, today))["realized_pnl"]

    pnl = await strat.session_pnl_today(today)
    if pnl is None:
        pnl = session_pnl([t for t in recent if t.strategy_key == strat.key], today)
    return pnl


async def _daily_rows(strat) -> tuple[dict[str, dict], str]:
    """Day-by-day realized P&L rows and where they came from ("sessions"/"ledger")."""
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.services.strategy_summary import daily_from_sessions, daily_from_trades

    rows = await strat.session_rows()
    if rows is not None:
        return daily_from_sessions(rows), "sessions"
    async with session_scope() as session:
        trades = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == strat.key,
                                      TradeRecord.status == "closed")
        )).scalars().all()
    return daily_from_trades(trades), "ledger"


async def _calendar(strat, year: int, today, recent) -> dict:
    from app.services.strategy_summary import pnl_calendar

    days, source = await _daily_rows(strat)
    # Ledger rows already include today's closed trades; a session row may not have
    # its P&L yet while the position is open, so today's partial figure fills it.
    tp = await _today_pnl(strat, today, recent) if source == "sessions" else None
    return {**pnl_calendar(days, year, today, tp), "source": source}


@router.get("")
async def list_all() -> dict:
    from app.services.strategy_summary import today_et

    today = today_et()
    recent = await _closed_trades_since(2)
    out = []
    async with session_scope() as session:
        for strat in list_strategies():
            st = await session.get(StrategyState, strat.key)
            # Realized P&L today, this month and this year from the app's records.
            # External runners keep their own records, so the app cannot report
            # theirs (None, shown as "—").
            pnl = month_pnl = year_pnl = None
            if strat.ready and not strat.external_runner:
                # A summary error must never blank the whole list (and its controls).
                try:
                    pnl = await _today_pnl(strat, today, recent)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Session P&L unavailable for %s: %s", strat.key, exc)
                try:
                    cal = await _calendar(strat, today.year, today, recent)
                    month_pnl, year_pnl = cal["month_to_date"], cal["year_to_date"]
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Month/year P&L unavailable for %s: %s", strat.key, exc)
            out.append({
                "key": strat.key,
                "name": strat.name,
                "ready": strat.ready,
                "archived": strat.archived,
                "status": st.status if st else "idle",
                "selected_symbol": st.selected_symbol if st else None,
                "capital_allocation": st.capital_allocation if st else 0.0,
                "running": engine_manager.is_running(strat.key),
                "external_runner": strat.external_runner,
                "activation_blocked": strat.activation_block_reason() if strat.ready else None,
                "category": strat.category if strat.ready else None,
                "universe": list(strat.universe) if strat.ready else [],
                "description": strat.description if strat.ready else None,
                "execution": strat.execution_label() if strat.ready else None,
                "has_backtest_reports": strat.ready and backtest_reports.has_reports(strat.key),
                "session_pnl": pnl,
                "month_pnl": month_pnl,
                "year_pnl": year_pnl,
            })
    return {"strategies": out, "session_date": today.isoformat()}


@router.get("/live-positions")
async def live_positions() -> dict:
    """Open option legs, unrealized P&L and today's realized P&L for each strategy."""
    from app.services import strategy_positions

    as_of = strategy_positions.positions_as_of()
    strategies = [s for s in list_strategies() if s.ready and not s.archived and not s.external_runner]

    async def snapshot(strat):
        try:
            return await strategy_positions.live_positions(strat, as_of)
        except Exception:  # one strategy's unavailable holdings must not hide the other
            logger.exception("Live positions unavailable for %s", strat.key)
            return None

    snapshots = await asyncio.gather(*(snapshot(s) for s in strategies))
    return {"session_date": as_of.date().isoformat(),
            "strategies": {s.key: snap for s, snap in zip(strategies, snapshots)}}


@router.get("/{key}/record")
async def record(key: str) -> dict:
    """Research snapshot for the Strategies screen: the stored backtest when there is
    one, else the strategy's own session store (the iron fly), else the app's trade ledger.
    External runners keep their own records ("external"); "none" before any result."""
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.services.strategy_summary import backtest_snapshot, paper_record

    strat = _require_ready(key)
    if strat.external_runner:
        return {"source": "external",
                "note": "Results are kept by the external runner, not this app."}
    snap = None if strat.backtest_note else backtest_snapshot(backtest_store.load(key))
    if snap:
        return snap
    try:
        own = await strat.research_record()  # e.g. the iron fly's session rows (source of truth)
    except Exception as exc:  # noqa: BLE001 - fall through to the ledger path
        logger.warning("Research record unavailable for %s: %s", key, exc)
        own = None
    if own:
        return own
    async with session_scope() as session:
        trades = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == key, TradeRecord.status == "closed")
        )).scalars().all()
    return paper_record(trades) or {"source": "none"}


@router.get("/{key}/pnl")
async def pnl(key: str, year: int | None = Query(default=None, ge=2000, le=2100)) -> dict:
    """Realized P&L by year, month and day for one strategy (New York dates), from
    the strategy's own session store or else its closed trade-ledger rows. Read-only;
    external runners keep their own records ("external")."""
    from app.services.strategy_summary import today_et

    strat = _require_ready(key)
    if strat.external_runner:
        return {"source": "external",
                "note": "Results are kept by the external runner, not this app."}
    today = today_et()
    return await _calendar(strat, year or today.year, today, await _closed_trades_since(2))


@router.get("/{key}")
async def detail(key: str) -> dict:
    strat = get_strategy(key)
    if strat is None:
        raise HTTPException(status_code=404, detail="Unknown strategy")
    st = await _state(key)
    last_signal, last_trade = await _last_event_times(key)
    position = await _open_position(key)
    trades_today = await _trades_today_count(key)
    running = engine_manager.is_running(key)
    # Live phase: a single strategy holds at most one position at a time. It is
    # "in_position" while that one trade is open, otherwise "scanning" for the
    # next setup while running. It can re-enter after an exit (many trades/day).
    if position is not None:
        phase = "in_position"
    elif running:
        phase = "scanning"
    else:
        phase = st.status if st else "idle"  # stopped / idle
    return {
        "overview": strat.overview(),
        "archived": strat.archived,
        "status": st.status if st else "idle",
        "phase": phase,
        "position": position,
        "trades_today": trades_today,
        "selected_symbol": st.selected_symbol if st else None,
        "direction": getattr(st, "direction", None) or "both",
        "capital_allocation": st.capital_allocation if st else 0.0,
        "contracts": st.contracts if st else 1,
        "running": running,
        "broker_connected": session_manager.is_authenticated(),
        "live_orders_enabled": get_settings().enable_live_orders,
        "last_signal_time": last_signal,
        "last_trade_time": last_trade,
        "external_runner": strat.external_runner,
        "activation_blocked": strat.activation_block_reason() if strat.ready else None,
        "external": strat.external_status() if strat.external_runner else None,
    }


async def _visible_open_trades(key: str):
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.services import strategy_positions

    async with session_scope() as session:
        stmt = (select(TradeRecord)
                .where(TradeRecord.strategy_key == key, TradeRecord.status == "open")
                .order_by(TradeRecord.entry_time.desc(), TradeRecord.id.desc()))
        rows = (await session.scalars(stmt)).all()
    now = strategy_positions.positions_as_of()
    return [t for t in rows if not strategy_positions.is_expired_option(t.symbol, now)]


async def _open_position(key: str) -> dict | None:
    """Most recently entered position still active in the strategy view."""
    positions = await _visible_open_trades(key)
    if not positions:
        return None
    t = positions[0]
    return {
        "symbol": t.symbol,
        "side": t.side,
        "quantity": t.quantity,
        "entry_price": t.entry_price,
        "entry_time": t.entry_time.isoformat() if t.entry_time else None,
        "stop": t.stop,
        "target": t.target,
    }


@router.get("/{key}/position")
async def position_detail(key: str) -> dict:
    """Full detail + live metrics for the strategy's open position (it holds at
    most one). Includes fill price, TP/SL, a best-effort live quote and the derived
    unrealized P&L, R-multiple and progress toward target. ``has_position`` is
    False when flat."""
    _require_ready(key)
    pos = await _open_position(key)
    if pos is None:
        return {"has_position": False}

    symbol = pos["symbol"]
    side = "long" if pos["side"] == "buy" else "short"
    direction = 1 if side == "long" else -1
    entry = pos.get("entry_price") or 0.0
    stop = pos.get("stop")
    target = pos.get("target")
    qty = pos.get("quantity") or 0

    # Best-effort live price (one-shot quote); degrade to null when disconnected.
    live = None
    try:
        from app.marketdata.facade import stock_quote
        q = (await stock_quote(symbol)) or {}
        live = q.get("last")
        if live is None and q.get("bid") is not None and q.get("ask") is not None:
            live = round((q["bid"] + q["ask"]) / 2, 4)
        if live is None:
            live = q.get("price")
    except Exception:  # noqa: BLE001 — never fail the page on a quote hiccup
        logger.exception("position quote fetch failed for %s", symbol)

    out: dict = {
        "has_position": True,
        "strategy_key": key,
        "symbol": symbol,
        "side": side,
        "quantity": qty,
        "fill_price": entry,
        "stop": stop,
        "target": target,
        "entry_time": pos.get("entry_time"),
        "live_price": live,
        "notional": round(entry * qty, 2) if entry and qty else None,
    }
    if live is not None and entry:
        out["unrealized_pnl"] = round((live - entry) * qty * direction, 2)
        out["unrealized_pct"] = round((live / entry - 1) * direction, 6)
    if entry and stop is not None:
        out["risk_per_share"] = round(abs(entry - stop), 4)
        if live is not None and abs(entry - stop):
            out["r_multiple"] = round((live - entry) * direction / abs(entry - stop), 3)
    if entry and target is not None:
        out["reward_per_share"] = round(abs(target - entry), 4)
        if live is not None and abs(target - entry):
            # 0 at entry, 1 at target (can exceed 1 / go negative toward stop).
            out["progress_to_target"] = round((live - entry) * direction / abs(target - entry), 4)
    return out


async def _trades_today_count(key: str) -> int:
    """Trades this strategy has taken today (open + closed), by entry/exit date."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.db.models import TradeRecord

    today = datetime.now(timezone.utc).date()
    async with session_scope() as session:
        rows = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == key)
        )).scalars().all()
    return sum(1 for t in rows if (t.entry_time or t.exit_time)
               and (t.entry_time or t.exit_time).date() == today)


async def _last_event_times(key: str) -> tuple[str | None, str | None]:
    """Most-recent signal-category and trade-category log timestamps for a strategy."""
    from sqlalchemy import select

    from app.db.models import LogEntry

    async def latest(category: str) -> str | None:
        async with session_scope() as session:
            stmt = (select(LogEntry.ts)
                    .where(LogEntry.strategy_key == key, LogEntry.category == category)
                    .order_by(LogEntry.ts.desc()).limit(1))
            ts = (await session.execute(stmt)).scalars().first()
            return ts.isoformat() if ts else None

    return await latest("signal"), await latest("trade")


class AllocationBody(BaseModel):
    amount: float = Field(..., ge=0, description="Dollar capital allocated to this strategy")


@router.put("/{key}/allocation")
async def set_allocation(key: str, body: AllocationBody) -> dict:
    _require_in_app(key)  # rejected for Coming-Soon strategies
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        st.capital_allocation = body.amount
    await log_event(f"Capital allocation set to ${body.amount:,.2f}",
                    category="action", strategy_key=key)
    return {"key": key, "capital_allocation": body.amount}


class DirectionBody(BaseModel):
    direction: str = Field(..., description="Trade-direction mode: long | short | both")


@router.put("/{key}/direction")
async def set_direction(key: str, body: DirectionBody) -> dict:
    """Set which sides may OPEN new positions (long / short / both). Live-editable:
    the worker re-reads it each cycle. Changing it only gates NEW entries — open
    positions keep riding their own exit rules (it never force-flattens)."""
    _require_in_app(key)  # rejected for Coming-Soon / externally-run strategies
    direction = (body.direction or "").lower().strip()
    if direction not in ("long", "short", "both"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="direction must be one of: long, short, both")
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        st.direction = direction
    await log_event(f"Direction set to {direction}", category="action", strategy_key=key)
    return {"key": key, "direction": direction}


@router.get("/{key}/positions")
async def positions(key: str) -> dict:
    """All currently-open positions for this (multi-position) strategy, newest
    first. The crossover holds up to one position per watchlist symbol."""
    _require_ready(key)
    rows = await _visible_open_trades(key)
    out = [{
        "symbol": t.symbol,
        "side": "long" if t.side == "buy" else "short",
        "quantity": t.quantity,
        "entry_price": t.entry_price,
        "entry_time": t.entry_time.isoformat() if t.entry_time else None,
        "stop": t.stop,
        "target": t.target,
        "notional": round((t.entry_price or 0) * (t.quantity or 0), 2),
    } for t in rows]
    return {"positions": out, "count": len(out)}


@router.get("/{key}/risk")
async def risk(key: str) -> dict:
    """The strategy's live risk-engine snapshot (open count, used cash/risk, the
    day's realized P&L and the daily-loss-halt state). The running engine is
    worker-local, so this is reconstructed from the DB the same way the worker
    rebuilds it on restart — the numbers match what the worker holds."""
    from app.engine.risk import RiskLimits
    from app.engine.worker import risk_snapshot_from_db

    _require_ready(key)
    st = await _state(key)
    equity = st.capital_allocation if st else 0.0
    snap = await risk_snapshot_from_db(key, equity, RiskLimits.from_settings())
    snap["direction"] = getattr(st, "direction", None) or "both"
    snap["running"] = engine_manager.is_running(key)
    return snap


@router.post("/{key}/activate")
async def activate(key: str) -> dict:
    strat = _require_ready(key)  # rejected for Coming-Soon strategies
    if (reason := strat.activation_block_reason()):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)
    if key == "spy_iron_fly":
        st = await _state(key)
        if st and st.status == "exiting":
            raise HTTPException(status_code=409, detail="Finishing the existing SPY session")
        if engine_manager.is_running(key):
            return {"key": key, "status": st.status if st else "scanning", "running": True}
    from app.engine.worker import run_strategy  # lazy: engine wiring

    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        st.status = "scanning"
    await engine_manager.start_worker(key, run_strategy(strat))
    await log_event("Strategy activated", category="action", strategy_key=key)
    return {"key": key, "status": "scanning", "running": True}


@router.get("/{key}/backtest")
async def backtest(
    key: str,
    symbol: str | None = None,
    start: str | None = None,
    end: str | None = None,
    capital: float | None = None,
    rr: float | None = None,
    stop_buffer: float | None = None,
    slope_min: float | None = None,
    stop_atr_mult: float | None = None,
    vol_multiplier: float | None = None,
    direction: str | None = None,
) -> dict:
    """Backtest results. Blocked (409) for Coming-Soon strategies — matching the
    spec that backtests aren't shown until rules exist. Query params carry the
    strategy page's backtest-config controls (``direction`` = long/short/both for
    the multi-position crossover)."""
    strat = _require_ready(key)
    if strat.external_runner or strat.backtest_note:
        return {"data_available": False,
                "note": strat.backtest_note or _EXTERNAL_BACKTEST_NOTE}
    from app.backtest import run_backtest

    overrides = {"symbol": symbol, "start": start, "end": end, "capital": capital,
                 "rr": rr, "stop_buffer": stop_buffer, "slope_min": slope_min,
                 "stop_atr_mult": stop_atr_mult, "vol_multiplier": vol_multiplier,
                 "direction": direction}
    overrides = {k: v for k, v in overrides.items() if v is not None}
    result = await run_backtest(strat, symbol, overrides)
    if result.get("data_available"):
        backtest_store.save(key, result)
    return result


@router.get("/{key}/backtest/last")
async def backtest_last(key: str) -> dict:
    """The most recent backtest result for this strategy, persisted locally so it
    reloads after a page/server restart. Returns ``{}`` when none is stored yet."""
    if _require_ready(key).backtest_note:
        return {}
    return backtest_store.load(key) or {}


@router.get("/{key}/backtest/reports")
def saved_reports(key: str) -> dict:
    """Completed option replays available locally, plus in-app backtester capability."""
    strat = _require_ready(key)
    return {"reports": backtest_reports.list_reports(key),
            "can_run": not (strat.external_runner or bool(strat.backtest_note))}


@router.get("/{key}/backtest/reports/{report_id}")
def saved_report(key: str, report_id: str) -> dict:
    _require_ready(key)
    report = backtest_reports.get_report(key, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Saved backtest report unavailable")
    return report


@router.get("/{key}/backtest/reports/{report_id}/trades")
def saved_report_trades(key: str, report_id: str) -> dict:
    """Per-day trade detail for a daily backtest, keyed by ISO date."""
    _require_ready(key)
    trades = backtest_reports.report_trades(key, report_id)
    if trades is None:
        raise HTTPException(status_code=404, detail="Trade detail unavailable for this report")
    return {"trades": trades}


@router.get("/{key}/backtest/reports/{report_id}/files/{filename}")
def saved_report_file(key: str, report_id: str, filename: str) -> FileResponse:
    _require_ready(key)
    path = backtest_reports.report_file(key, report_id, filename)
    if path is None:
        raise HTTPException(status_code=404, detail="Saved report file unavailable")
    return FileResponse(path, filename=filename)


@router.get("/{key}/backtest/stream")
async def backtest_stream(
    key: str,
    symbol: str | None = None,
    start: str | None = None,
    end: str | None = None,
    capital: float | None = None,
    rr: float | None = None,
    stop_buffer: float | None = None,
    slope_min: float | None = None,
    stop_atr_mult: float | None = None,
    vol_multiplier: float | None = None,
    direction: str | None = None,
) -> StreamingResponse:
    """Same backtest as ``/backtest`` but streams NDJSON progress while the universe
    is scanned, then a final result line. Each line is one JSON object:
    ``{"type":"progress","scanned":i,"total":n,"symbol":...}`` during the scan,
    then ``{"type":"result","result":{...}}`` (or ``{"type":"error","detail":...}``).
    The page renders a determinate progress bar from the progress lines."""
    strat = _require_in_app(key)
    if strat.backtest_note:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=strat.backtest_note)
    from app.backtest import run_backtest

    overrides = {"symbol": symbol, "start": start, "end": end, "capital": capital,
                 "rr": rr, "stop_buffer": stop_buffer, "slope_min": slope_min,
                 "stop_atr_mult": stop_atr_mult, "vol_multiplier": vol_multiplier,
                 "direction": direction}
    overrides = {k: v for k, v in overrides.items() if v is not None}

    queue: asyncio.Queue = asyncio.Queue()

    def on_progress(scanned: int, total: int, sym: str) -> None:
        # Called from the scan loop (same event loop); never blocks.
        queue.put_nowait({"type": "progress", "scanned": scanned, "total": total, "symbol": sym})

    async def runner() -> None:
        try:
            result = await run_backtest(strat, symbol, overrides, on_progress=on_progress)
            if result.get("data_available"):
                backtest_store.save(key, result)  # persist so it reloads after restart
            await queue.put({"type": "result", "result": result})
        except Exception as exc:  # noqa: BLE001 — surface as a stream error, not a 500
            await queue.put({"type": "error", "detail": str(exc) or repr(exc)})
        finally:
            await queue.put(None)  # sentinel: stream complete

    async def generate():
        task = asyncio.create_task(runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield json.dumps(item) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(generate(), media_type="application/x-ndjson")


class OptimizeBody(BaseModel):
    grid: dict[str, list[float]] | None = Field(
        default=None, description="param-field → list of values to sweep (None = default grid)")
    directions: list[str] | None = Field(default=None, description="subset of long/short/both")
    objective: str = Field(default="net_profit", description="metric to rank by (higher = better)")
    capital: float = Field(default=2000.0, ge=0)
    # Realistic per-side slippage so the ranking reflects keepable (net-of-cost) profit
    # rather than a cost-free mirage. 0 = gross.
    slippage_per_side_bps: float = Field(default=5.0, ge=0)
    start: str | None = None
    end: str | None = None


@router.post("/{key}/optimize/stream")
async def optimize_stream(key: str, body: OptimizeBody) -> StreamingResponse:
    """Grid-search the strategy's params over the watchlist, ranked by ``objective``.
    Streams NDJSON: ``{"type":"progress",...}`` while the watchlist history is
    fetched once, then ``{"type":"result","result":{...}}`` with the ranked combos
    (or ``{"type":"error",...}``). Multi-position (crossover) only."""
    strat = _require_ready(key)
    if not (getattr(strat, "is_multi_position", False) and hasattr(strat, "optimize")):
        raise HTTPException(status_code=400,
                            detail="Optimization is only available for the multi-position crossover.")
    directions = [d.lower() for d in (body.directions or ["long", "short", "both"])
                  if d.lower() in ("long", "short", "both")] or ["both"]
    symbols = get_settings().watchlist_symbols

    queue: asyncio.Queue = asyncio.Queue()

    def on_progress(scanned: int, total: int, sym: str) -> None:
        queue.put_nowait({"type": "progress", "scanned": scanned, "total": total, "symbol": sym})

    async def runner() -> None:
        try:
            result = await strat.optimize(
                symbols, grid=body.grid, directions=directions, objective=body.objective,
                capital=body.capital, start=body.start, end=body.end,
                slippage_per_side_bps=body.slippage_per_side_bps, on_progress=on_progress)
            await queue.put({"type": "result", "result": result})
        except Exception as exc:  # noqa: BLE001 — surface as a stream error, not a 500
            await queue.put({"type": "error", "detail": str(exc) or repr(exc)})
        finally:
            await queue.put(None)

    async def generate():
        task = asyncio.create_task(runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield json.dumps(item) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@router.get("/{key}/selection-history")
async def selection_history(
    key: str,
    start: str | None = None,
    end: str | None = None,
    capital: float = 2000.0,
) -> dict:
    """Per-day daily-stock-selection history across the universe (Section 8).

    Heavy: scans every universe symbol's cached history. Degrades to an empty list
    with a note when no candle data is cached yet (e.g. before sign-in)."""
    strat = _require_ready(key)
    if not hasattr(strat, "selection_history"):
        return {"days": [], "universe_size": 0, "note": "Not supported for this strategy."}
    from app.engine.universe import get_universe

    universe = await get_universe()
    return await strat.selection_history(universe, start=start, end=end, capital=capital)


@router.post("/{key}/stop")
async def stop(key: str) -> dict:
    strat = get_strategy(key)
    if strat is None:
        raise HTTPException(status_code=404, detail="Unknown strategy")
    if strat.archived:
        raise HTTPException(status_code=409, detail=strat.activation_block_reason())
    # Persist exit-only intent first. A restart during cancellation must never re-arm entries.
    if key == "spy_iron_fly":
        async with session_scope() as session:
            st = await session.get(StrategyState, key)
            st.status = "exiting"
        from app.strategies.iron_fly import store
        if engine_manager.is_running(key) and await store.has_unfinished(key):
            # Let the in-flight order finish and persist its fills before the worker exits.
            await log_event("SPY entries paused; managing the existing session", category="action", strategy_key=key)
            return {"key": key, "status": "exiting", "was_running": True}
    stopped = await engine_manager.stop_worker(key)
    if key == "spy_iron_fly":
        if await store.has_unfinished(key):
            await engine_manager.start_worker(key, strat.manage_existing())
            await log_event("SPY entries paused; managing the existing session", category="action", strategy_key=key)
            return {"key": key, "status": "exiting", "was_running": stopped}
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        if st:
            st.status = "stopped"
            st.selected_symbol = None
    await log_event("Strategy stopped", category="action", strategy_key=key)
    return {"key": key, "status": "stopped", "was_running": stopped}
