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


def _utc(at) -> str | None:
    if at is None:
        return None
    if isinstance(at, str):
        at = datetime.fromisoformat(at)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _overlaid(symbol: str) -> list:
    return [s for s in list_strategies() if symbol in getattr(s, "chart_symbols", ())]


def _pnl(snap: dict | None) -> dict | None:
    """The live_positions figures, unchanged: open = unrealized (gross), realized = net
    of fees as booked, total = both or null with the reason."""
    if snap is None:
        return {"open": None, "realized": None, "total": None, "approximate": False,
                "provisional": False, "reason": "Positions unavailable"}
    open_, realized = snap.get("unrealized_pnl"), snap.get("realized_pnl")
    if snap.get("positions") is None:
        open_reason = "The entry order is working; no legs yet"
    else:
        open_reason = "A leg has no usable mark; open P&L unknown"
    reason = None
    if open_ is None:
        reason = open_reason
    elif realized is None:
        reason = "Realized P&L not priced yet"
    elif snap.get("approximate"):
        reason = snap.get("approximate_reason")
    total = round(open_ + realized, 2) if open_ is not None and realized is not None else None
    return {"open": open_, "realized": realized, "total": total,
            "approximate": bool(snap.get("approximate")) and total is not None,
            "provisional": snap.get("pnl_status") == "provisional",
            "reason": reason}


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
    """Today's pnl_samples, oldest first (STUB: the sampler lands later in this PR)."""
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
