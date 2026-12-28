"""Connection routes (Tastytrade OAuth probe status; no login/credentials flow).

Auth is a Tastytrade OAuth-pair readiness probe: there is no interactive login, only
a provider secret + refresh token verified against Tastytrade. The frontend shows
connection status and can force a re-probe via /connect."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.auth.manager import session_manager
from app.broker.status import is_ready_cached, probe
from app.config import get_settings
from app.tastytrade.session import reset_tt_session

logger = logging.getLogger("trading.auth")

router = APIRouter(prefix="/api/auth", tags=["auth"])



class ConnectionStatus(BaseModel):
    connected: bool
    host: str | None = None
    port: int | None = None
    client_id: int | None = None
    account: str = ""
    accounts: list[str] = []
    detail: str | None = None
    reason: str | None = None        # why not connected, in plain words (never a value)
    conn_state: str = "disconnected"
    # Kept for clients using the original status response.
    safe_mode: bool = False
    safe_mode_reason: str | None = None


async def _status() -> ConnectionStatus:
    result = await probe()
    detail = result if (result and result != "ok") else None
    # No account here: this is the Tastytrade (market data) badge, polled every few
    # seconds. The masked Alpaca account is on GET /api/auth/alpaca (cached).
    ready = is_ready_cached()
    from app.broker import status as _bs
    reason = None if ready else (_bs.explain(result) or _bs.config_problem())
    if detail is None and not ready:
        detail = _bs.config_problem()      # e.g. "unparsable in .env", not just None
    return ConnectionStatus(
        connected=ready,
        host=None, port=None, client_id=None,
        account="", accounts=[], detail=detail, reason=reason,
        conn_state="ready" if ready else "disconnected",
    )


@router.get("/status", response_model=ConnectionStatus)
async def status_endpoint() -> ConnectionStatus:
    """Ungated — the frontend polls this for the connection badge."""
    return await _status()


@router.post("/connect", response_model=ConnectionStatus)
async def connect() -> ConnectionStatus:
    """Force a fresh Tastytrade OAuth probe. Returns status (detail set on rejection)."""
    said = None
    try:
        said = await probe(force=True)
    except Exception as exc:  # noqa: BLE001 — probe() itself doesn't raise; defensive
        logger.warning("Tastytrade probe failed: %s", exc)
    out = await _status()
    if said and said.startswith("waiting") and not out.connected:
        from app.broker.status import explain
        out.detail, out.reason = said, explain(said)     # pressed too early: when the next try is
    return out


@router.post("/disconnect", response_model=ConnectionStatus)
async def disconnect() -> ConnectionStatus:
    session_manager.disconnect()
    return await _status()


class TTCredsBody(BaseModel):
    provider_secret: str | None = None
    refresh_token: str | None = None


def _tt_state() -> dict:
    from app.broker import status as _bstatus
    from app.marketdata.facade import data_status
    s = get_settings()
    return {"configured": bool(s.tt_provider_secret and s.tt_refresh_token),
            "has_secret": bool(s.tt_provider_secret),
            "has_refresh": bool(s.tt_refresh_token),
            "problem": _bstatus.config_problem(),      # names a setting, never a value
            **data_status()}


@router.get("/tastytrade")
async def tt_status(probe: bool = False) -> dict:
    from app.broker import status as _bstatus
    return {**_tt_state(), "probe": await _bstatus.probe(force=probe)}


@router.get("/alpaca")
async def alpaca_status(probe: bool = False) -> dict:
    """Read-only Alpaca account status for the API tab (no secrets returned)."""
    from app.services.alpaca_status import fetch_alpaca_status
    return await fetch_alpaca_status(force=probe)


@router.put("/tastytrade")
async def tt_save(body: TTCredsBody) -> dict:
    """Persist Tastytrade OAuth creds to the settings file and apply them live (no
    restart). Gate, then disk, then memory: a refused or failed save changes nothing
    (409 when this process may not write settings, ADR-0008)."""
    from app import settings_file

    s = get_settings()
    updates: dict[str, str] = {}
    if body.provider_secret is not None:
        updates["TT_PROVIDER_SECRET"] = body.provider_secret.strip()
    if body.refresh_token is not None:
        updates["TT_REFRESH_TOKEN"] = body.refresh_token.strip()
    if updates:
        from app.providers import get_historical_provider

        try:
            settings_file.write_env(updates)
        except settings_file.SettingsReadOnly as exc:
            raise HTTPException(status_code=409,
                                detail=f"{settings_file.READ_ONLY_DETAIL} ({exc})") from exc
        except settings_file.SettingsFileProblem as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if "TT_PROVIDER_SECRET" in updates:
            s.tt_provider_secret = updates["TT_PROVIDER_SECRET"]
        if "TT_REFRESH_TOKEN" in updates:
            s.tt_refresh_token = updates["TT_REFRESH_TOKEN"]
        reset_tt_session()
        get_historical_provider.cache_clear()
    # Validate the pair against Tastytrade right away: a secret/refresh-token mismatch
    # ("invalid_grant") otherwise fails silently later, with everything on fallback.
    return {**_tt_state(), "probe": await probe(force=True)}
