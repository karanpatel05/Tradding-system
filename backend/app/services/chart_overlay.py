"""The chart overlay's P&L parts and its once-a-minute P&L sampler (ADR-0028).

``pnl_parts`` turns a ``strategy_positions.live_positions`` snapshot into the overlay's
``pnl`` object with no formula of its own. ``run_pnl_sampler`` (started by
``_trader_services``, so only in the process holding the trader lock, the live service,
ADR-0008) stores one ``pnl_samples`` row per strategy per minute from the entry until
the session close, and prunes rows older than 365 days once a day after the close. It
never touches orders: a failure is logged and the minute is skipped.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger("trading.chart_overlay")

RETENTION_DAYS = 365
SAMPLE_SECONDS = 60
_pruned_on: date | None = None


def utc_iso(at) -> str | None:
    if at is None:
        return None
    if isinstance(at, str):
        at = datetime.fromisoformat(at)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def pnl_parts(snap: dict | None) -> dict:
    """open = unrealized (gross), realized = net of fees as booked, total = both, or
    null with the reason; approximate/provisional carried from live_positions."""
    if snap is None:
        return {"open": None, "realized": None, "total": None, "approximate": False,
                "provisional": False, "reason": "Positions unavailable"}
    open_, realized = snap.get("unrealized_pnl"), snap.get("realized_pnl")
    reason = None
    if open_ is None:
        reason = ("The entry order is working; no legs yet" if snap.get("positions") is None
                  else "A leg has no usable mark; open P&L unknown")
    elif realized is None:
        reason = "Realized P&L not priced yet"
    elif snap.get("approximate"):
        reason = snap.get("approximate_reason")
    total = round(open_ + realized, 2) if open_ is not None and realized is not None else None
    return {"open": open_, "realized": realized, "total": total,
            "approximate": bool(snap.get("approximate")) and total is not None,
            "provisional": snap.get("pnl_status") == "provisional",
            "reason": reason}


async def series(key: str, day: date) -> list[dict]:
    """Today's samples for ``key``, oldest first: [{t (UTC Z), total}]."""
    from app.db.base import session_scope
    from app.db.models import PnlSample

    async with session_scope() as db:
        rows = (await db.scalars(select(PnlSample).where(
            PnlSample.strategy_key == key, PnlSample.session_date == day
        ).order_by(PnlSample.t))).all()
    return [{"t": utc_iso(r.t), "total": r.total} for r in rows]


def _close_of(session: dict, day: date) -> datetime | None:
    if session.get("close_time") is not None:
        return session["close_time"]
    from app.services import market
    return market.regular_session_close(day)


async def _sample(strat, now: datetime) -> bool:
    """Store this minute's sample for ``strat`` when it is between entry and close."""
    from app.db.base import session_scope
    from app.db.models import PnlSample
    from app.services import strategy_positions
    from app.services.market import ET

    as_of = now.astimezone(ET)
    day = as_of.date()
    session = await strat.chart_session(day)
    if not session or session.get("state") != "open":
        return False
    close = _close_of(session, day)
    entry = session.get("entry_time")
    if close is None or as_of >= close or (entry is not None and as_of < entry):
        return False
    pnl = pnl_parts(await strategy_positions.live_positions(strat, as_of))
    minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    try:
        async with session_scope() as db:
            db.add(PnlSample(strategy_key=strat.key, session_date=day, t=minute,
                             open=pnl["open"], realized=pnl["realized"], total=pnl["total"],
                             approximate=pnl["approximate"]))
    except IntegrityError:
        return False                                   # this minute is already sampled
    return True


async def prune(now: datetime) -> int:
    from app.db.base import session_scope
    from app.db.models import PnlSample

    cutoff = now.astimezone(timezone.utc) - timedelta(days=RETENTION_DAYS)
    async with session_scope() as db:
        result = await db.execute(delete(PnlSample).where(PnlSample.t < cutoff))
    return result.rowcount or 0


async def sample_once(now: datetime | None = None) -> None:
    """One pass over the overlaid strategies; each failure is logged, never raised."""
    global _pruned_on
    from app.services.market import ET, regular_session_close
    from app.strategies.registry import list_strategies

    now = now or datetime.now(timezone.utc)
    for strat in list_strategies():
        if not getattr(strat, "chart_symbols", ()):
            continue
        try:
            await _sample(strat, now)
        except Exception:  # noqa: BLE001 - the chart never reaches a trading path
            logger.warning("P&L sample failed for %s", strat.key, exc_info=True)
    day = now.astimezone(ET).date()
    close = regular_session_close(day)
    if _pruned_on != day and (close is None or now.astimezone(ET) >= close):
        try:
            removed = await prune(now)
            _pruned_on = day
            if removed:
                logger.info("Pruned %d P&L samples older than %d days", removed, RETENTION_DAYS)
        except Exception:  # noqa: BLE001
            logger.warning("P&L sample prune failed", exc_info=True)


async def run_pnl_sampler() -> None:
    """Trader-lock holder only (the live service): a pass at the start of every minute.
    Never raises; a failed pass is logged and the next minute runs."""
    while True:
        try:
            await sample_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("P&L sampler pass failed")
        now = datetime.now(timezone.utc)
        await asyncio.sleep(SAMPLE_SECONDS - now.second - now.microsecond / 1e6 + 0.5)
