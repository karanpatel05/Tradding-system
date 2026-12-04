"""One summary per strategy for the Strategies screen, keyed by the stable strategy key.

Each block has one owner: controls (``strategy_controls``), sizing (the strategy's
``sizing`` hook, i.e. the runner's own calculation), session phase
(``strategy_session``) and holdings counts (``strategy_positions``, the same snapshot
the Positions ledger serves). The routes add the legacy flat fields alongside.
"""
from __future__ import annotations

import logging
from datetime import datetime

from app.services import strategy_positions
from app.services.strategy_controls import controls
from app.services.strategy_performance import links
from app.services.strategy_session import phase

logger = logging.getLogger("trading.strategies")


async def sizing_of(strat, state) -> dict | None:
    try:
        return await strat.sizing(state)
    except Exception as exc:  # noqa: BLE001 - one strategy's store must not blank the list
        logger.warning("Sizing unavailable for %s: %s", strat.key, exc)
        return None


async def holdings_of(strat, as_of: datetime) -> dict | None:
    """Counts from the Positions snapshot, or None for strategies the app does not track."""
    if not strategy_positions.tracked([strat]):
        return None
    try:
        snapshot = await strategy_positions.tracked_holdings(strat, as_of)
    except Exception as exc:  # noqa: BLE001 - the ledger reports the same failure per strategy
        logger.warning("Holdings unavailable for %s: %s", strat.key, exc)
        return holdings_block(exc)
    return holdings_block(snapshot)


_UNSET = object()


def holdings_block(snapshot) -> dict | None:
    """The directory's holdings counts from a ``tracked_holdings`` snapshot (None when
    untracked; an Exception when it could not be read)."""
    if snapshot is None:
        return None
    if isinstance(snapshot, Exception):
        return {"available": False, "open_legs": None, "closed_today": None,
                "pending_settlement": False, "realized_pnl": None}
    return {"available": True, **strategy_positions.holding_counts(snapshot),
            "realized_pnl": snapshot.get("realized_pnl")}


async def blocks(strat, state, running: bool, as_of: datetime, *, holdings=_UNSET,
                 blocked=_UNSET) -> dict:
    """The directory's structured blocks for one strategy. ``holdings`` and
    ``blocked`` may be passed in when the caller already computed them; a Coming-Soon
    strategy has no sizing or holdings to compute."""
    if strat.ready:
        sizing = await sizing_of(strat, state)
        if holdings is _UNSET:
            holdings = await holdings_of(strat, as_of)
    else:
        sizing = holdings = None
    status = state.status if state else "idle"
    return {
        "controls": controls(strat, state, running, sizing,
                             **({} if blocked is _UNSET else {"blocked": blocked})),
        "sizing": sizing,
        "holdings": holdings,
        "session": {"phase": phase(strat, status, running, holdings),
                    "realized_pnl": holdings["realized_pnl"] if holdings else None},
        "links": links(strat.key) if strat.ready else None,
    }


def totals(summaries: list[dict]) -> dict:
    """Figures across strategies. Allocated capital adds only dollar budgets
    (``applies_to_allocated_capital``) of running strategies; equity-sized
    strategies report their sizing equity instead, never a budget."""
    running = [s for s in summaries if s["controls"]["running"] and s["ready"] and not s["archived"]]
    budgets = [s["sizing"]["budget"] for s in running
               if s.get("sizing") and s["sizing"].get("applies_to_allocated_capital")]
    tracked = [s for s in summaries if s.get("holdings")]
    pnls = [s["session"]["realized_pnl"] for s in tracked]
    return {"ready": sum(1 for s in summaries if s["ready"] and not s["archived"]),
            "running": len(running),
            "allocated_capital": round(sum(b or 0.0 for b in budgets), 2),
            "open_legs": (sum(s["holdings"]["open_legs"] for s in tracked)
                          if all(s["holdings"]["open_legs"] is not None for s in tracked) else None),
            "session_realized_pnl": (round(sum(pnls), 2)
                                     if tracked and all(p is not None for p in pnls) else None)}
