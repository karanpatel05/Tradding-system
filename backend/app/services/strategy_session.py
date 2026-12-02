"""Session state for one strategy: phase, today's session row, latest event and the
day's scheduled actions. The detail route and the directory both read phase here."""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import LogEntry

logger = logging.getLogger("trading.strategies")


def phase(strat, status: str, running: bool, counts: dict | None) -> str:
    """Where the strategy is in its session.

    ``managing_exits`` (paused, still finishing a session) is reported apart from a plain
    pause; open legs come from the same holdings snapshot as Positions, so a four-leg fly
    is in position while any leg is open."""
    if not strat.ready:
        return "coming_soon"
    if strat.external_runner:
        return "external"
    counts = counts or {}
    if status == "exiting":
        return "managing_exits"
    if counts.get("open_legs"):
        return "in_position"
    if running:
        return "scanning"
    if counts.get("pending_settlement"):
        return "awaiting_settlement"
    return status or "idle"


async def _latest(key: str, category: str | None = None) -> LogEntry | None:
    stmt = select(LogEntry).where(LogEntry.strategy_key == key)
    if category:
        stmt = stmt.where(LogEntry.category == category)
    async with session_scope() as session:
        return (await session.execute(stmt.order_by(LogEntry.ts.desc(), LogEntry.id.desc())
                                      .limit(1))).scalars().first()


async def last_event_times(key: str) -> tuple[str | None, str | None]:
    """Most recent signal and trade log timestamps."""
    signal, trade = await _latest(key, "signal"), await _latest(key, "trade")
    return (signal.ts.isoformat() if signal else None, trade.ts.isoformat() if trade else None)


async def session_state(strat, status: str, running: bool, counts: dict | None, today) -> dict:
    """Phase plus today's session, the latest event and the scheduled actions."""
    out = {"phase": phase(strat, status, running, counts), "date": today.isoformat(),
           "today": None, "latest_event": None, "scheduled": []}
    if not strat.ready:
        return out
    try:
        out["today"] = await strat.session_today(today)
    except Exception as exc:  # noqa: BLE001 - a store error must not hide the controls
        logger.warning("Session row unavailable for %s: %s", strat.key, exc)
    latest = await _latest(strat.key)
    if latest is not None:
        out["latest_event"] = {"ts": latest.ts.isoformat(), "category": latest.category,
                               "level": latest.level, "message": latest.message}
    try:
        out["scheduled"] = strat.schedule(today)
    except Exception as exc:  # noqa: BLE001 - calendar data outside its range
        logger.warning("Schedule unavailable for %s: %s", strat.key, exc)
    return out
