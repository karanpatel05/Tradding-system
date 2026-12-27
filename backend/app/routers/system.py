"""System operations: broker reconciliation and the service's state."""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from app.broker.status import is_ready_cached, probe
from app.engine.recovery import run_recovery
from app.services.alerts import send_alert

logger = logging.getLogger("trading.system")

router = APIRouter(prefix="/api/system", tags=["system"])


@router.post("/resume", deprecated=True)
async def resume() -> dict:
    """Retain the older client's on-demand broker check."""
    try:
        reconciled = await run_recovery()
    except Exception as exc:
        reconciled = False
        logger.exception("On-demand broker reconciliation failed")
        await send_alert("reconciliation_failed", f"On-demand broker reconciliation failed ({type(exc).__name__})")
    await probe(force=True)
    return {"conn_state": "ready" if is_ready_cached() else "disconnected",
            "reconciled": reconciled, "safe_mode": False, "safe_mode_reason": None}


@router.put("/live-orders", deprecated=True)
async def set_live_orders() -> dict:
    """The removed switch (ADR-0029): an old open tab gets a plain answer. PR D drops it."""
    raise HTTPException(status_code=410, detail=(
        "Order routing can no longer be switched off here. Use each strategy's On/Off, a cap "
        "of 0, or Kill. Reload this page."))


@router.get("/status")
def account_status() -> dict:
    """The account mode for the dashboard's LIVE badge and the team's checks (ADR-0023:
    it moves off the public /health; the login PR protects this route). Never a key:
    in live mode only whether the live keys are set."""
    from app import settings_file
    from app.broker import account_mode
    from app.engine import order_arming
    from app.release import release
    out = {"mode": account_mode.mode(), "broker": f"alpaca-{account_mode.mode()}",
           # Deprecated (ADR-0029), kept for one release: the switch is gone.
           "live_orders_enabled": not account_mode.leftover_switch_off(),
           **order_arming.health(),            # the reason text lives here, not on /health
           **settings_file.health()}           # settings_writable (+ settings_reason)
    if (block := account_mode.entries_blocked_text()):
        out["entries_blocked"] = block
        if (by := account_mode.entries_blocked_by_settings()):
            out["entries_blocked_by_settings"] = by     # ["QQQ"], ["XSP"] or both
    if (bad := account_mode.settings_problems()):
        out["settings_problems"] = bad         # names only, also those that block nothing
    if account_mode.is_live():
        out["live_keys_set"] = account_mode.live_keys_set()
    out["tastytrade"] = _tastytrade_state()
    out["release"] = release()                 # ADR-0030: {running, recorded, problem}
    return out


def _tastytrade_state() -> dict:
    """The Tastytrade (market data) connection for the monitor token's pre-open check
    (/api/auth/status isn't on its read-only list, and its probe() can start a refresh).
    From the cached probe ONLY: no request, no refresh, no secret (the cached text is the
    rejection's own message, cut to 200 characters by the probe)."""
    from app.broker import status as bs
    result = bs._cache.get("result")
    ready = bs.is_ready_cached()
    out = {"connected": ready, "conn_state": "ready" if ready else "disconnected"}
    if not ready:
        if result is None and bs._cache.get("at", 0.0) == 0.0:   # no probe has run yet
            out["detail"] = out["reason"] = "not checked yet"
        else:
            out["detail"] = result if result else "not configured"
            out["reason"] = bs.explain(result) or bs.config_problem()   # in plain words
    return out
