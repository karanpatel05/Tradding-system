"""Research results for the Backtests tab. Read-only, and separate from live and paper P&L.
The login guard (ADR-0023) covers this route like every other; no script token opens it."""
from __future__ import annotations

from fastapi import APIRouter

from app.services import strategy_comparison

router = APIRouter(prefix="/api/research", tags=["research"])


@router.get("/strategy-comparison")
def get_strategy_comparison() -> dict:
    """The research backtests side by side, or ``status: not_published``."""
    return strategy_comparison.current()
