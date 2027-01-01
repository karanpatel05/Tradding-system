"""The QQQ credit spreads: read-only view of the in-app sessions, and for main of the external
daemon."""
from __future__ import annotations

from fastapi import APIRouter

from app.strategies.registry import get_strategy

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


async def _sessions(key: str) -> dict:
    from app.services.fee_display import add_session_fees
    strat = get_strategy(key)
    return await add_session_fees(strat, await strat.status_view())


@router.get("/qqq_credit_spread/sessions")
async def sessions() -> dict:
    """Recent days: status, spread, fills, checkpoint decision, P&L; daemon state."""
    return await _sessions("qqq_credit_spread")


@router.get("/qqq_range_edge/sessions")
async def range_edge_sessions() -> dict:
    """The same for range-edge, without the daemon: that one is main's."""
    return await _sessions("qqq_range_edge")
