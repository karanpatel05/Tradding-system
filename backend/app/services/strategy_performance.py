"""Recorded paper results and historical backtests, kept apart and labelled by source.

Recorded paper sessions come from the strategy's own session store (or the app's trade
ledger for strategies without one). Backtests are historical simulations: the saved
replay reports plus the last in-app backtest run. Neither stands in for the other.
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import TradeRecord
from app.services import backtest_reports, backtest_store
from app.services.strategy_summary import backtest_snapshot, paper_record

logger = logging.getLogger("trading.strategies")

LABELS = {
    "sessions": "Recorded paper sessions",
    "paper": "Paper trade ledger",
    "backtest": "Historical backtest",
    "external": "Kept by the external runner",
    "none": "No results yet",
}


def labelled(record: dict) -> dict:
    return {**record, "label": LABELS.get(record.get("source"), record.get("source"))}


def links(key: str) -> dict:
    """The Strategies screen's existing deep links (App.jsx reads these parameters)."""
    return {"overview": f"/?strategy={key}", "backtests": f"/?backtest={key}"}


async def paper(strat) -> dict:
    """Recorded paper results only: the session store, else the trade ledger."""
    if strat.external_runner:
        return labelled({"source": "external",
                         "note": "Results are kept by the external runner, not this app."})
    try:
        own = await strat.research_record()
    except Exception as exc:  # noqa: BLE001 - fall through to the ledger path
        logger.warning("Research record unavailable for %s: %s", strat.key, exc)
        own = None
    if own:
        return labelled(own)
    async with session_scope() as session:
        trades = (await session.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == strat.key, TradeRecord.status == "closed"))).scalars().all()
    return labelled(paper_record(trades) or {"source": "none"})


def last_backtest(strat) -> dict | None:
    """Snapshot of the last in-app backtest run, when the app's backtester applies."""
    if strat.external_runner or strat.backtest_note:
        return None
    snap = backtest_snapshot(backtest_store.load(strat.key))
    return labelled(snap) if snap else None


def backtests(strat) -> dict:
    """Historical backtests only: saved replay reports and the last in-app run."""
    return {"source": "backtest", "label": LABELS["backtest"],
            "reports": backtest_reports.list_reports(strat.key),
            "can_run": not (strat.external_runner or bool(strat.backtest_note)),
            "note": strat.backtest_note, "last_run": last_backtest(strat)}


async def research_record(strat) -> dict:
    """The legacy ``/record`` precedence: the stored backtest when there is one, else the
    recorded paper results. Each result carries its ``source`` and ``label``."""
    if strat.external_runner:
        return await paper(strat)
    return last_backtest(strat) or await paper(strat)
