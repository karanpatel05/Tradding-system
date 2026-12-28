"""Start/pause eligibility for the Strategies screen, and the pause itself.

One place decides a strategy's operational state, which controls apply and why a
control is refused. The routes enforce the same checks the contract reports, so a
client never has to infer them from strategy names.
"""
from __future__ import annotations

import asyncio
import logging

from app.db.base import session_scope
from app.db.models import StrategyState
from app.engine import entry_block
from app.engine.manager import engine_manager
from app.services.journal import log_event

#: Display labels, matching the screens' existing status vocabulary.
LABELS = {
    "coming_soon": "Coming soon",
    "managing_exits": "Managing exits",
    "archived": "Archived",
    "running": "Running",
    "external": "External",
    "blocked": "Blocked",
    "paused": "Paused",
}

logger = logging.getLogger("trading.strategy_controls")


def coming_soon_reason(strat) -> str:
    return (f"{strat.name} is Coming Soon — it cannot be activated, "
            f"allocated capital, or selected to trade yet.")


def external_reason(strat, blocked=None) -> str:
    if blocked is None:
        blocked = strat.activation_block_reason()
    return f"{strat.name} runs outside this app; {blocked or 'it is not controlled here.'}"


def finishing_reason(strat) -> str:
    underlying = strat.universe[0] if strat.universe else strat.name
    return f"Finishing the existing {underlying} session"


def operational_state(strat, status: str, running: bool, blocked: str | None) -> str:
    """Paused and managing exits stay distinct: a managed-exit strategy that was paused
    with a session open keeps running in ``exiting`` until that session finishes."""
    if not strat.ready:
        return "coming_soon"
    if status == "exiting":
        return "managing_exits"
    if strat.archived:
        return "archived"
    if running:
        return "running"
    if strat.external_runner:
        return "external"
    if blocked:
        return "blocked"
    return "paused"


_UNSET = object()


def controls(strat, state: StrategyState | None, running: bool, sizing: dict | None = None,
             blocked=_UNSET) -> dict:
    """Operational state, the controls that apply now, and why the others do not.
    ``blocked``: the strategy's activation block reason when the caller already has it
    (it can spawn a process check), else it is computed here."""
    status = state.status if state else "idle"
    if blocked is _UNSET:
        blocked = strat.activation_block_reason() if strat.ready else None
    kind = operational_state(strat, status, running, blocked)
    in_app = strat.ready and not strat.archived and not strat.external_runner
    can_pause = in_app and running and kind != "managing_exits"
    can_start = in_app and not running and kind not in ("managing_exits", "blocked")
    # Only the reason that applies is built: the external one runs the activation check.
    if kind == "coming_soon":
        reason = coming_soon_reason(strat)
    elif kind == "managing_exits":
        reason = finishing_reason(strat)
    elif kind == "external":
        reason = external_reason(strat, blocked)
    elif kind in ("archived", "blocked"):
        reason = blocked
    else:
        reason = None
    actions = [a for a, ok in (("start", can_start), ("pause", can_pause)) if ok]
    if in_app and sizing and sizing.get("editable"):
        actions.append("set_allocation")
    if strat.archived:
        actions.append("view_history")
    return {"state": kind, "label": LABELS[kind], "running": running,
            "can_start": can_start, "can_pause": can_pause,
            "blocked_reason": reason, "actions": actions}


def start_refusal(strat, state: StrategyState | None, running: bool) -> str | None:
    """Why ``POST /activate`` must refuse (409), or None. The Coming-Soon gate is
    checked by the route first, because it answers before any state lookup."""
    from app.engine import order_arming, trader_lock
    if (reason := trader_lock.observer_reason() or order_arming.block_reason()):
        return reason
    if (reason := strat.activation_block_reason()):
        return reason
    if strat.external_runner:
        return external_reason(strat)
    if strat.managed_exit and state is not None and state.status == "exiting":
        return finishing_reason(strat)
    return None


async def _end_entry_wait(strat) -> None:
    """A strategy waiting at its entry signal for clean data (the optional
    ``end_entry_wait(reason) -> list`` hook) ends that wait as skipped on every pause
    path, so a later Start never resumes it and enters late. A failure never fails the
    pause itself: it is logged and journaled at error level."""
    if not hasattr(strat, "end_entry_wait"):
        return
    try:
        await strat.end_entry_wait("strategy paused or stopped during the entry wait (no order was sent)")
    except Exception:  # noqa: BLE001 - the pause itself succeeded
        logger.exception("Ending the entry wait failed for %s", strat.key)
        try:                # the DB that failed the hook may fail this write too: never raise
            await log_event("Could not end the saved entry wait; check the session before "
                            "starting again", level="error", category="system",
                            strategy_key=strat.key)
        except Exception:  # noqa: BLE001
            logger.exception("journal write failed for %s", strat.key)


ENTRY_WAIT, ENTRY_STEP = 8.0, 0.25        # s: how long Pause's answer waits for the cancel


async def pause(strat) -> dict:
    """Stop new entries. For a strategy with ``pause_blocks_entry`` no opening order leaves the
    app from the first line on, whatever fails after it, and the answer's ``entry`` says what is
    left: an order that may still fill, spreads that are held."""
    if not getattr(strat, "pause_blocks_entry", False):
        return await _pause(strat)
    entry_block.block(strat.key)
    out = await _pause(strat)
    return {**out, "entry": await _entry_left(strat)}


async def _entry_left(strat) -> dict:
    """Wait a few seconds for the worker to cancel its entry order and confirm it."""
    state = {"order_may_fill": None, "held": None}
    for i in range(int(ENTRY_WAIT / ENTRY_STEP) + 1):
        if i:
            await asyncio.sleep(ENTRY_STEP)
        try:
            state = await strat.entry_state()
        except Exception:  # noqa: BLE001 - said below as "can't tell"
            logger.exception("The state of %s's entry can't be read", strat.key)
            state = {"order_may_fill": None, "held": None}
            continue
        if not state["order_may_fill"]:
            break
    may, held = state["order_may_fill"], state["held"]
    if may is None:
        text = "The app can't tell whether an entry order is still working. Check Alpaca."
    elif may:
        text = "An entry order may still fill. Check Alpaca."
    else:
        text = "No entry order is working."
    if held:
        text += f" {held} spread{'s are' if held > 1 else ' is'} held; pausing doesn't close {'them' if held > 1 else 'it'}."
    elif may is False:
        text += " No spread is held."
    return {**state, "text": text}


async def _pause(strat) -> dict:
    """A managed-exit strategy with an unfinished session keeps a
    worker managing that session (status ``exiting``); otherwise the worker stops."""
    key = strat.key
    underlying = strat.universe[0] if strat.universe else strat.name
    managing = f"{underlying} entries paused; managing the existing session"
    if strat.managed_exit:
        # Persist exit-only intent first. A restart during cancellation must never re-arm entries.
        async with session_scope() as session:
            st = await session.get(StrategyState, key)
            st.status = "exiting"
        if engine_manager.is_running(key) and await strat.has_unfinished_session():
            # Let the in-flight order finish and persist its fills before the worker exits.
            # Its worker keeps running here, so a saved entry wait is ended now (the
            # strategy's hook must be safe to call while its worker runs).
            await _end_entry_wait(strat)
            await log_event(managing, category="action", strategy_key=key)
            return {"key": key, "status": "exiting", "was_running": True}
    stopped = await engine_manager.stop_worker(key)
    await _end_entry_wait(strat)
    if strat.managed_exit and await strat.has_unfinished_session():
        from app.engine import order_arming
        if (why := order_arming.block_reason()) is not None:
            # "exiting" stays saved, for whichever process next trades this database.
            note = f"{underlying} entries paused, but the open session is NOT managed here: {why}"
            await log_event(note, level="error", category="action", strategy_key=key)
            return {"key": key, "status": "exiting", "was_running": stopped, "note": note}
        await engine_manager.start_worker(key, strat.manage_existing())
        await log_event(managing, category="action", strategy_key=key)
        return {"key": key, "status": "exiting", "was_running": stopped}
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        if st:
            st.status = "stopped"
            st.selected_symbol = None
    await log_event("Strategy stopped", category="action", strategy_key=key)
    return {"key": key, "status": "stopped", "was_running": stopped}
