"""Strategy registry: the 5 strategies and DB-state seeding.

To add real logic later: implement a ``BaseStrategy`` subclass with ``ready=True``
and replace the corresponding ``ComingSoonStrategy`` entry here. Nothing else in
the engine or API changes.
"""

from __future__ import annotations

from sqlalchemy import select

from app.config import get_settings
from app.db.base import session_scope
from app.db.models import StrategyState, SystemFlag
from app.strategies.base import BaseStrategy, ComingSoonStrategy
from app.strategies.qqq_credit_spread import QqqCreditSpreadStrategy
from app.strategies.qqq_range_edge import QqqRangeEdgeStrategy
from app.strategies.iron_fly.strategy import XspIronFlyStrategy

settings = get_settings()

# XSP (cash-settled) is the live fly. The SPY iron fly was removed from the app
# (ADR-0013); its DB rows stay for the record and the ledger reads its frozen expiry
# history through app.broker.legacy_spy.
_qqq = QqqCreditSpreadStrategy()
_xsp = XspIronFlyStrategy()
_edge = QqqRangeEdgeStrategy()          # off, and refusing while it isn't ready (ADR-0032)
_STRATEGIES: dict[str, BaseStrategy] = {
    _qqq.key: _qqq,
    _xsp.key: _xsp,
    **{
        f"strategy_{i}": ComingSoonStrategy(key=f"strategy_{i}", name=f"Strategy {i}")
        for i in range(2, settings.max_strategies)
    },
    _edge.key: _edge,
}


def list_strategies() -> list[BaseStrategy]:
    return list(_STRATEGIES.values())


def get_strategy(key: str) -> BaseStrategy | None:
    return _STRATEGIES.get(key)


XSP_RELIST_FLAG = "xsp_fly_relisted"


async def _stop_relisted_xsp_once(session) -> None:
    """The XSP fly was retired (PR #26) and is listed again. A ``xsp_iron_fly`` status
    row left from before its removal (e.g. ``scanning``) must never auto-start XSP at
    the first boot of this code: once, set it to ``idle``, so the operator turns XSP
    on explicitly. A SystemFlag marks it done; later boots resume XSP normally."""
    if await session.get(SystemFlag, XSP_RELIST_FLAG) is not None:
        return
    state = await session.get(StrategyState, _xsp.key)
    before = state.status if state is not None else None
    if state is not None and state.status != "idle":
        state.status = "idle"
    session.add(SystemFlag(key=XSP_RELIST_FLAG, on=True,
                           reason=f"XSP fly listed again; prior status {before!r} set to idle"))
    await session.flush()


async def seed_strategy_state() -> None:
    """Ensure a StrategyState row exists for each registered strategy. Keeps the
    DB ``ready`` flag in sync with the code (source of truth = the strategy class)."""
    async with session_scope() as session:
        await _stop_relisted_xsp_once(session)
        existing = {
            row.key
            for row in (await session.execute(select(StrategyState))).scalars().all()
        }
        for strat in _STRATEGIES.values():
            if strat.key not in existing:
                session.add(StrategyState(
                    key=strat.key, name=strat.name, ready=strat.ready, status="idle",
                ))
            else:
                # Sync the ready flag + name in case code changed (e.g. a strategy
                # was removed and its slot reverted to a Coming Soon placeholder).
                state = await session.get(StrategyState, strat.key)
                if state and (state.ready != strat.ready or state.name != strat.name):
                    state.ready = strat.ready
                    state.name = strat.name
                if state and not state.ready and state.status != "idle":
                    state.status = "idle"
                # A blocked strategy (e.g. one that runs outside this app) must never
                # come back up as active from a persisted status.
                if (state and state.status in ("scanning", "active", "paused")
                        and strat.resume_block_reason()):
                    state.status = "idle"
