"""The chart's strategy overlay (ADR-0028): today's P&L, price lines and P&L series for
the strategies that declare the charted symbol in ``chart_symbols``.

Read-only, login only (not on the monitor token's list), cached 5 s per symbol and
shared by every pane. P&L comes ONLY from ``strategy_positions.live_positions``, the
same figures as Positions: realized net of fees + open before closing fees.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query

from app.services.chart_data import ChartDataError, normalize_symbol
from app.strategies.registry import list_strategies

logger = logging.getLogger("trading.chart_overlay")
router = APIRouter(prefix="/api/chart", tags=["chart"])

CACHE_SECONDS = 5.0
_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = {}


from app.services.chart_overlay import pnl_parts as _pnl, series as _series_rows, utc_iso as _utc


def _overlaid(symbol: str) -> list:
    return [s for s in list_strategies() if symbol in getattr(s, "chart_symbols", ())]


async def _strategy(strat, as_of: datetime) -> dict:
    from app.services import market, strategy_positions

    day = as_of.date()
    close = market.regular_session_close(day)
    out = {"key": strat.key, "name": strat.name, "state": "no_position",
           "day": day.isoformat(), "entry_time": None, "close_time": _utc(close),
           "banner": None, "pnl": None, "lines": [], "series": []}
    try:
        session = await strat.chart_session(day)
    except Exception:  # noqa: BLE001 - a read failure shows no position, never a 500
        logger.exception("Chart overlay: session read failed for %s", strat.key)
        session = None
    if not session:
        return out
    out.update(state=session["state"], entry_time=_utc(session.get("entry_time")),
               banner=session.get("banner"))
    if session.get("close_time") is not None:          # the strategy's own plan close
        out["close_time"] = _utc(session["close_time"])
    try:
        snap = await strategy_positions.live_positions(strat, as_of)
    except Exception:  # noqa: BLE001
        logger.exception("Chart overlay: live positions failed for %s", strat.key)
        snap = None
    out["pnl"] = _pnl(snap)
    try:
        out["lines"] = list(await strat.chart_overlay(session))
    except Exception:  # noqa: BLE001
        logger.exception("Chart overlay: lines failed for %s", strat.key)
    out["series"] = await _series(strat.key, day)
    return out


async def _series(key: str, day) -> list[dict]:
    """Today's pnl_samples in every state (the day's line stays visible after the
    close); a read failure shows no line, never a 500."""
    try:
        return await _series_rows(key, day)
    except Exception:  # noqa: BLE001
        logger.exception("Chart overlay: series read failed for %s", key)
        return []


async def overlay(symbol: str) -> dict:
    from app.services import strategy_positions

    strategies = _overlaid(symbol)
    if not strategies:
        return {"symbol": symbol, "as_of": _utc(datetime.now(timezone.utc)), "strategies": []}
    as_of = strategy_positions.positions_as_of()
    items = await asyncio.gather(*(_strategy(s, as_of) for s in strategies))
    return {"symbol": symbol, "as_of": _utc(as_of), "strategies": list(items)}


@router.get("/strategy-overlay")
async def strategy_overlay(symbol: str = Query(..., max_length=16)) -> dict:
    try:
        symbol = normalize_symbol(symbol)
    except ChartDataError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hit = _cache.get(symbol)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    lock = _locks.setdefault(symbol, asyncio.Lock())
    async with lock:                                   # one read per symbol per 5 s
        hit = _cache.get(symbol)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        body = await overlay(symbol)
        _cache[symbol] = (time.monotonic(), body)
        return body
