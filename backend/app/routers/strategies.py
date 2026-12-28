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


async def _today_pnl(strat, today, recent, fly_snapshot: dict | None = None) -> float | None:
    """Realized P&L today: the strategy's own session figure when it has one, else
    its closed ledger trades that exited today (New York date). ``fly_snapshot``: the
    iron fly's holdings for ``today`` when the caller already has them."""
    from app.services.strategy_summary import session_pnl

    from app.strategies.iron_fly.store import FLY_KEYS
    if strat.key in FLY_KEYS:
        if fly_snapshot is not None:
            return fly_snapshot["realized_pnl"]
        from app.services.strategy_positions import holdings
        return (await holdings(strat, today))["realized_pnl"]

    from app.services.unpriced import unpriced_days
    if today in await unpriced_days(strat.key):
        return None                       # an unknown price: never the known legs alone
    pnl = await strat.session_pnl_today(today)
    if pnl is None:
        pnl = session_pnl([t for t in recent if t.strategy_key == strat.key], today)
    return pnl


async def _daily_rows(strat) -> tuple[dict[str, dict], str]:
    """Day-by-day realized P&L rows and where they came from ("sessions"/"ledger")."""
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.services.strategy_summary import (daily_from_sessions, daily_from_trades,
                                               mark_unpriced)
    from app.services.unpriced import unpriced_days

    from app.services.fee_reconciler import apply_to_days, trueups

    ups = await trueups(strat.key)       # ADR-0012: booked days show Alpaca's real fees
    unpriced = await unpriced_days(strat.key)
    rows = await strat.session_rows()
    if rows is not None:
        return mark_unpriced(apply_to_days(strat.key, daily_from_sessions(rows), ups),
                             unpriced), "sessions"
    async with session_scope() as session:
        trades = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == strat.key,
                                      TradeRecord.status == "closed")
        )).scalars().all()
    return mark_unpriced(apply_to_days(strat.key, daily_from_trades(trades), ups),
                         unpriced), "ledger"


_UNSET = object()


async def _calendar(strat, year: int, today, recent, today_pnl=_UNSET) -> dict:
    from app.services.strategy_summary import pnl_calendar

    days, source = await _daily_rows(strat)
    # Ledger rows already include today's closed trades; a session row may not have
    # its P&L yet while the position is open, so today's partial figure fills it.
    tp = None
    if source == "sessions":
        tp = await _today_pnl(strat, today, recent) if today_pnl is _UNSET else today_pnl
    return {**pnl_calendar(days, year, today, tp), "source": source}


async def _summaries() -> tuple[list[dict], object]:
    """Directory summaries, one per strategy in registry order: the legacy flat fields
    plus the structured ``controls``/``sizing``/``session``/``holdings`` blocks.

    Built concurrently, one task per strategy, and each strategy's expensive parts are
    computed once: its holdings snapshot (the iron fly's today P&L, its calendar and
    the holdings block all read it), and its activation block reason (which can run a
    process check, so it runs off the event loop)."""
    from sqlalchemy import select

    from app.services import strategy_positions
    from app.services.strategy_summary import today_et

    today = today_et()
    as_of = strategy_positions.positions_as_of()
    recent = await _closed_trades_since(2)
    strategies = list_strategies()
    await _know_the_shares(strategies)
    async with session_scope() as session:
        states = {row.key: row for row in (await session.execute(select(StrategyState))).scalars()}
    out = await asyncio.gather(*(_summary(strat, states.get(strat.key), today, as_of, recent)
                                 for strat in strategies))
    return list(out), today


async def _know_the_shares(strategies) -> None:
    """A strategy that is off by default says why it can't be started by the share this process
    knows. After a restart nothing has read it yet: read it once, or its card can't say."""
    from app.services import fund_allocation
    if any(s.off_by_default and fund_allocation.known_percent(s.key) is None for s in strategies):
        try:
            await fund_allocation.get_percents()
        except Exception:  # noqa: BLE001 - its card then says that it can't be read
            logger.warning("The shares can't be read for the strategy list", exc_info=True)


async def _summary(strat, st, today, as_of, recent) -> dict:
    from app.services import strategy_directory, strategy_positions

    running = engine_manager.is_running(strat.key)
    blocked = await asyncio.to_thread(strat.activation_block_reason) if strat.ready else None
    snapshot = None          # this strategy's holdings, read once
    if strategy_positions.tracked([strat]):
        try:
            snapshot = await strategy_positions.tracked_holdings(strat, as_of)
        except Exception as exc:  # noqa: BLE001 - the ledger reports the same failure
            logger.warning("Holdings unavailable for %s: %s", strat.key, exc)
            snapshot = exc
    usable = snapshot if isinstance(snapshot, dict) and as_of.date() == today else None
    # Realized P&L today, this month and this year from the app's records.
    # External runners keep their own records, so the app cannot report theirs
    # (None, shown as "—").
    pnl = month_pnl = year_pnl = None
    month_unpriced = year_unpriced = 0
    if strat.ready and not strat.external_runner:
        # A summary error must never blank the whole list (and its controls).
        have_pnl = False
        try:
            pnl = await _today_pnl(strat, today, recent, fly_snapshot=usable)
            have_pnl = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Session P&L unavailable for %s: %s", strat.key, exc)
        try:
            cal = await _calendar(strat, today.year, today, recent,
                                  **({"today_pnl": pnl} if have_pnl else {}))
            month_pnl, year_pnl = cal["month_to_date"], cal["year_to_date"]
            month_unpriced = cal["month_to_date_unpriced_count"]
            year_unpriced = cal["year_to_date_unpriced_count"]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Month/year P&L unavailable for %s: %s", strat.key, exc)
    return {
        "key": strat.key,
        "name": strat.name,
        "ready": strat.ready,
        "archived": strat.archived,
        "status": st.status if st else "idle",
        "selected_symbol": st.selected_symbol if st else None,
        # Legacy: the stored column. Read ``sizing`` for how the runner sizes.
        "capital_allocation": st.capital_allocation if st else 0.0,
        "running": running,
        "external_runner": strat.external_runner,
        "activation_blocked": blocked,
        "category": strat.category if strat.ready else None,
        "universe": list(strat.universe) if strat.ready else [],
        "description": strat.description if strat.ready else None,
        "execution": strat.execution_label() if strat.ready else None,
        "has_backtest_reports": strat.ready and backtest_reports.has_reports(strat.key),
        "session_pnl": pnl,
        "month_pnl": month_pnl,
        "year_pnl": year_pnl,
        "month_unpriced_count": month_unpriced,
        "year_unpriced_count": year_unpriced,
        **await strategy_directory.blocks(
            strat, st, running, as_of, blocked=blocked,
            holdings=strategy_directory.holdings_block(snapshot)),
    }


@router.get("")
async def list_all() -> dict:
    from app.services.strategy_directory import totals

    out, today = await _summaries()
    return {"strategies": out, "session_date": today.isoformat(), "totals": totals(out),
            "notices": await _notices()}


async def _notices() -> list[dict]:
    """App-wide banner notices, collected from each ready strategy (``notices()``,
    DB reads only). A strategy whose read fails adds nothing; the list never fails."""
    found: list[dict] = []
    for strat in list_strategies():
        if not getattr(strat, "ready", False):
            continue
        try:
            found.extend(await strat.notices() or [])
        except Exception:  # noqa: BLE001
            logger.exception("notices read failed for %s", strat.key)
    return found


@router.get("/directory")
async def directory() -> dict:
    """The same summaries keyed by strategy key, with registry order and totals."""
    from app.services.strategy_directory import totals

    out, today = await _summaries()
    return {"session_date": today.isoformat(), "order": [s["key"] for s in out],
            "strategies": {s["key"]: s for s in out}, "totals": totals(out)}


@router.get("/live-positions")
async def live_positions(strategy: str | None = Query(default=None, max_length=64)) -> dict:
    """Every tracked leg (options and assigned shares) with marks, unrealized and
    today's realized P&L, quote availability and pending settlement, for all tracked
    strategies or the one named by ``strategy``. This is the authoritative holdings
    ledger; the directory's leg counts come from the same snapshot."""
    from app.services import strategy_positions

    as_of = strategy_positions.positions_as_of()
    strategies = strategy_positions.tracked(list_strategies())
    if strategy is not None:
        strat = get_strategy(strategy)
        if strat is None:
            raise HTTPException(status_code=404, detail="Unknown strategy")
        if strat not in strategies:
            raise HTTPException(status_code=409,
                                detail=f"{strat.name} has no holdings tracked by this app")
        strategies = [strat]

    async def snapshot(strat):
        from app.services.fee_display import add_live_fees
        try:
            snap = await strategy_positions.live_positions(strat, as_of)
        except Exception:  # one strategy's unavailable holdings must not hide the other
            logger.exception("Live positions unavailable for %s", strat.key)
            return None
        return await add_live_fees(strat, snap, as_of.date())

    snapshots = await asyncio.gather(*(snapshot(s) for s in strategies))
    return {"session_date": as_of.date().isoformat(),
            "strategies": {s.key: snap for s, snap in zip(strategies, snapshots)}}


@router.get("/{key}/record")
async def record(key: str) -> dict:
    """Research snapshot for the Strategies screen: the stored backtest when there is
    one, else the strategy's own session store (the iron fly), else the app's trade ledger.
    External runners keep their own records ("external"); "none" before any result.
    Every result carries ``source`` and ``label``; ``/performance`` keeps them apart."""
    from app.services import strategy_performance

    return await strategy_performance.research_record(_require_ready(key))


@router.get("/{key}/performance")
async def performance(key: str) -> dict:
    """Recorded paper sessions and historical backtests side by side, never merged,
    plus the screen's deep links."""
    from app.services import strategy_performance as perf

    strat = _require_ready(key)
    return {"paper": await perf.paper(strat), "backtests": perf.backtests(strat),
            "links": perf.links(key)}


@router.get("/{key}/performance/paper")
async def performance_paper(key: str) -> dict:
    from app.services import strategy_performance as perf

    return await perf.paper(_require_ready(key))


@router.get("/{key}/performance/backtests")
async def performance_backtests(key: str) -> dict:
    from app.services import strategy_performance as perf

    return perf.backtests(_require_ready(key))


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
    from app.services import strategy_directory, strategy_positions, strategy_session
    from app.services.strategy_controls import controls
    from app.services.strategy_summary import today_et

    st = await _state(key)
    status_now = st.status if st else "idle"
    last_signal, last_trade = await strategy_session.last_event_times(key)
    position = await _open_position(key)
    trades_today = await _trades_today_count(key)
    running = engine_manager.is_running(key)
    as_of = strategy_positions.positions_as_of()
    holdings = None
    if strategy_positions.tracked([strat]):
        try:
            snapshot = await strategy_positions.tracked_holdings(strat, as_of)
            holdings = {"available": True, **strategy_positions.holding_counts(snapshot),
                        "positions": snapshot["positions"], "expiry": snapshot.get("expiry"),
                        "ledger": f"/api/strategies/live-positions?strategy={key}"}
        except Exception as exc:  # noqa: BLE001 - the page still loads its controls
            logger.warning("Holdings unavailable for %s: %s", key, exc)
            holdings = {"available": False, "open_legs": None, "closed_today": None,
                        "pending_settlement": False, "positions": None,
                        "ledger": f"/api/strategies/live-positions?strategy={key}"}
    elif position is not None:
        # Untracked strategies keep their trade-ledger view.
        holdings = {"available": True, "open_legs": len(await _visible_open_trades(key)),
                    "closed_today": None, "pending_settlement": False, "positions": None}
    session = await strategy_session.session_state(strat, status_now, running, holdings, today_et())
    sizing = await strategy_directory.sizing_of(strat, st)
    await _know_the_shares([strat])
    blocked = await asyncio.to_thread(strat.activation_block_reason) if strat.ready else None
    return {
        "overview": strat.overview(),
        "archived": strat.archived,
        "status": status_now,
        # Legacy: equals session.phase, which owns it.
        "phase": session["phase"],
        "session": session,
        "controls": controls(strat, st, running, sizing, blocked=blocked),
        "sizing": sizing,
        "holdings": holdings,
        **strat.extra_detail(),
        # Legacy: the most recently entered open trade only. Read ``holdings`` (or the
        # live-positions ledger) for every open leg.
        "position": position,
        "trades_today": trades_today,
        "selected_symbol": st.selected_symbol if st else None,
        "direction": getattr(st, "direction", None) or "both",
        "capital_allocation": st.capital_allocation if st else 0.0,
        "contracts": st.contracts if st else 1,
        "running": running,
        "broker_connected": session_manager.is_authenticated(),
        "last_signal_time": last_signal,
        "last_trade_time": last_trade,
        "external_runner": strat.external_runner,
        "activation_blocked": blocked,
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
    """Trades this strategy has taken today (open + closed), by entry/exit date on the
    market (New York) calendar; stored times are UTC."""
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.services.strategy_summary import et_date, today_et

    today = today_et()
    async with session_scope() as session:
        rows = (await session.execute(
            select(TradeRecord).where(TradeRecord.strategy_key == key)
        )).scalars().all()
    return sum(1 for t in rows if (t.entry_time or t.exit_time)
               and et_date(t.entry_time or t.exit_time) == today)


class AllocationBody(BaseModel):
    amount: float = Field(..., ge=0, description="Dollar capital allocated to this strategy")


@router.put("/{key}/allocation")
async def set_allocation(key: str, body: AllocationBody) -> dict:
    from app.services.strategy_directory import sizing_of

    strat = _require_in_app(key)  # rejected for Coming-Soon strategies
    sizing = await sizing_of(strat, await _state(key))
    if sizing is not None and not sizing.get("editable"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"{strat.name} sizes from {sizing.get('source')}; "
                                   "there is no allocation to set.")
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
    """All currently-open trade-ledger positions for this strategy, newest first."""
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
    """The strategy's risk state. A strategy with its own risk rules (XSP fly, QQQ
    spread) reports them (``source: "strategy"``: its real halt, loss limit, fund and
    max loss). Others get the live risk-engine snapshot (``source: "risk_engine"``:
    open count, used cash/risk, the day's realized P&L and the daily-loss-halt state),
    reconstructed from the DB the same way the worker rebuilds it on restart."""
    from app.engine.risk import RiskLimits
    from app.engine.worker import risk_snapshot_from_db

    strat = _require_ready(key)
    st = await _state(key)
    own = await strat.risk_view()
    if own is not None:
        own["running"] = engine_manager.is_running(key)
        return own
    equity = st.capital_allocation if st else 0.0
    snap = await risk_snapshot_from_db(key, equity, RiskLimits.from_settings())
    snap["direction"] = getattr(st, "direction", None) or "both"
    snap["running"] = engine_manager.is_running(key)
    snap["source"] = "risk_engine"
    return snap


@router.post("/{key}/activate")
async def activate(key: str) -> dict:
    from app.services.strategy_controls import control_lock

    strat = _require_ready(key)  # rejected for Coming-Soon strategies
    lock = control_lock(key)
    if lock.locked():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="A pause or a start is still being finished. Try again in a moment.")
    async with lock:
        return await _activate(key, strat)


async def _activate(key: str, strat) -> dict:
    from app.engine import entry_block
    from app.engine.worker import run_strategy  # lazy: engine wiring
    from app.services.strategy_controls import finishing_reason, start_refusal

    held, presses = entry_block.blocked(key), entry_block.number(key)
    if strat.off_by_default:                     # its check needs the share, which only a read brings
        from app.services import fund_allocation
        try:
            await fund_allocation.get_percents()
        except Exception:  # noqa: BLE001 - the check then refuses and says why
            logger.warning("The shares can't be read before a Start", exc_info=True)
    st = await _state(key)
    if (reason := start_refusal(strat, st, engine_manager.is_running(key))):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=reason)
    if strat.managed_exit and engine_manager.is_running(key):
        if not held:
            return {"key": key, "status": st.status if st else "scanning", "running": True}
        # A pause that couldn't be saved. Its worker sends no new entry any more: it finishes a
        # day in flight, and otherwise makes way for a new one.
        if await strat.has_unfinished_session():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=finishing_reason(strat))

    async with session_scope() as session:
        (await session.get(StrategyState, key)).status = "scanning"
    if entry_block.number(key) != presses:       # Pause was pressed meanwhile: it wins
        async with session_scope() as session:
            (await session.get(StrategyState, key)).status = "stopped"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Not started: Pause was pressed meanwhile.")
    entry_block.lift(key)                        # only now: a Start that fails lifts nothing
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
    strategy page's backtest-config controls (``direction`` = long/short/both)."""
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


@router.post("/{key}/stop")
async def stop(key: str) -> dict:
    from app.services.strategy_controls import PauseNotSaved, pause

    strat = get_strategy(key)
    if strat is None:
        raise HTTPException(status_code=404, detail="Unknown strategy")
    if strat.archived:
        raise HTTPException(status_code=409, detail=strat.activation_block_reason())
    try:
        return await pause(strat)
    except PauseNotSaved as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from exc
