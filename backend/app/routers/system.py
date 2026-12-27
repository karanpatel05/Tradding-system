"""System operations for broker reconciliation and the live-orders master switch."""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.broker.status import is_ready_cached, probe
from app.config import get_settings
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


class LiveOrdersBody(BaseModel):
    enabled: bool


@router.put("/live-orders")
async def set_live_orders(body: LiveOrdersBody) -> dict:
    """Flip the ENABLE_LIVE_ORDERS master gate at runtime.

    Persist to the settings file FIRST: if the write fails, the in-memory gate must
    not disagree with what survives a restart. The UI asks the operator to
    type LIVE before submitting the change.

    Refused (409) while any trade is open, in either direction: a trade opened simulated
    was never sent to Alpaca (flipping ON would send real closes for it), and one sent to
    Alpaca would be "closed" by a simulated fill after flipping OFF."""
    from app import settings_file

    s = get_settings()
    old = s.enable_live_orders
    ok, why = settings_file.writes_allowed()
    if not ok:
        raise HTTPException(status_code=409, detail=f"{settings_file.READ_ONLY_DETAIL} ({why})")
    if old != body.enabled:
        from app.broker.account_mode import account_label
        acct = account_label()
        n_open = await _open_trade_count()
        if n_open:
            raise HTTPException(
                status_code=409,
                detail=f"{n_open} open trade(s): close or flatten them before switching "
                       f"order routing ({acct if old else 'Simulated'} -> "
                       f"{acct if body.enabled else 'Simulated'}).")
    try:
        settings_file.write_env({"ENABLE_LIVE_ORDERS": "true" if body.enabled else "false"})
    except settings_file.SettingsReadOnly as exc:
        raise HTTPException(status_code=409,
                            detail=f"{settings_file.READ_ONLY_DETAIL} ({exc})") from exc
    except settings_file.SettingsFileProblem as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    s.enable_live_orders = body.enabled
    if old != body.enabled:
        logger.warning(
            "[LIVE-ORDERS] switched %s -> %s (%s)",
            "ON" if old else "OFF", "ON" if body.enabled else "OFF",
            f"ORDERS -> {acct.upper()}" if body.enabled else "simulated fills",
        )
    return {"live_orders_enabled": s.enable_live_orders}


async def _open_trade_count() -> int:
    from sqlalchemy import func, select

    from app.db.base import session_scope
    from app.db.models import TradeRecord
    async with session_scope() as s:
        return int((await s.execute(select(func.count()).select_from(TradeRecord).where(
            TradeRecord.status == "open"))).scalar_one())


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
           "live_orders_enabled": get_settings().enable_live_orders,
           **order_arming.health(),            # the reason text lives here, not on /health
           **settings_file.health()}           # settings_writable (+ settings_reason)
    if (block := account_mode.entries_block_reason()):
        out["entries_blocked"] = block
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
