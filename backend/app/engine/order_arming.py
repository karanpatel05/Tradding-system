"""Only an armed live service may write to Alpaca (ADR-0029).

A process starts UNARMED. ``alpaca_client.trading_base()``, which every POST and DELETE
to Alpaca goes through, refuses while it is, so a test, a preview, a worktree, a script or
a backend started by hand can't place or cancel an order, whatever keys it holds.

``arm()`` is called once, by the app's startup (main.py's lifespan), and checks the facts
itself:

* the live launcher started this process (``settings_file.is_live_service``: a flag in
  the process environment, set only by scripts/run_live.sh and the hosted compose file);
* it isn't an observer of the single-trader lock, and nobody switched that lock off
  (``TRADER_LOCK=off``). A lock file that can't be taken still fails open, as before:
  a folder permission problem must not block Kill;
* the account mode's startup check passed.

``disarm()`` is called once, at shutdown, after the workers stop and before the lock is
released. Nothing else disarms a process: Kill, closes and stops never lose the ability
to write while it runs (the 09:15 account re-check blocks new entries only).

It stops accidents, not intent: whoever sets the launcher's flag by hand can arm a process.
tests/test_order_arming.py pins the callers, and that every Alpaca write passes through
``trading_base()``.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("trading.order_arming")

NOT_LIVE = "it was not started as the live service"
_armed = False
_why = NOT_LIVE                     # why it isn't armed; meaningful only while it isn't


def _problem() -> str | None:
    from app import settings_file
    from app.broker import account_mode
    from app.engine import trader_lock
    if not settings_file.is_live_service():
        return NOT_LIVE
    if trader_lock.is_observer():
        return trader_lock.observer_reason() or "it is an observer"
    if trader_lock.opted_out():
        return f"the single-trader lock is switched off ({trader_lock.OPT_OUT_ENV})"
    if not account_mode.startup_check_passed():
        return "the account mode's startup check has not passed"
    return None


def arm() -> str | None:
    """Allow this process to write to Alpaca. Returns None, or why it stays unarmed."""
    global _armed, _why
    why = _problem()
    _armed = why is None
    if why is None:
        logger.warning("ORDERS ARMED: this process may write to Alpaca")
        return None
    _why = why
    logger.warning("Orders are NOT armed: this process can't write to Alpaca: %s", why)
    return why


def disarm() -> None:
    """At shutdown only, before the trader lock is released."""
    global _armed, _why
    _armed, _why = False, "it is shutting down"


def is_armed() -> bool:
    return _armed


def block_reason() -> str | None:
    """Why this process can't send or cancel an order, or None when it can."""
    if _armed:
        return None
    from app.engine import trader_lock
    why = _why                          # an observer never got as far as arm()
    if trader_lock.is_observer():
        why = trader_lock.observer_reason() or "it is an observer"
    return f"this process can't send orders: {why}"


def health() -> dict:
    """The trader state for /health and /api/system/status: a process that can't write
    to Alpaca is not the trader, whatever the lock says."""
    from app.engine import trader_lock
    out = trader_lock.health()
    if out["trader"] and not _armed:
        return {**out, "trader": False, "trader_reason": block_reason()}
    return out
