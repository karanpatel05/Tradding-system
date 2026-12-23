"""Login, logout and the login state (ADR-0023). No route sets or clears the password
or the account mode: the password is CLI-only (scripts/set_password.py)."""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from app.auth import session as auth

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/session", tags=["session"])


def _secure(request: Request) -> bool:
    return auth.request_scheme(request.scope) == "https"


def _busy() -> JSONResponse:
    return JSONResponse({"detail": "The login store is busy; try again"}, status_code=503,
                        headers={"Retry-After": "1"})


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@router.get("")
async def session_state(request: Request):
    """Open: what the login screen needs. Never the password, a hash or a session id."""
    state = auth.password_state()
    try:
        info = await auth.validate_session(request.cookies.get(auth.COOKIE)) \
            if state == "set" else None
    except auth.SessionStoreBusy:
        return _busy()
    out = {"authenticated": info is not None, "required": auth.auth_required(),
           "password_set": state == "set"}
    if info is not None:
        out["expires_at"] = _iso(info.expires_at)
    return out


async def _password_from(request: Request) -> str | None:
    """The body's password, parsed here (not by a pydantic model) so that no error reply
    ever echoes what was typed."""
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return None
    password = data.get("password") if isinstance(data, dict) else None
    if not isinstance(password, str) or not 1 <= len(password) <= auth.MAX_PASSWORD_LENGTH:
        return None
    return password


@router.post("/login", status_code=204)
async def login(request: Request) -> Response:
    password = await _password_from(request)
    if password is None:
        return JSONResponse({"detail": "Send {\"password\": \"...\"} (1 to "
                                       f"{auth.MAX_PASSWORD_LENGTH} characters)"},
                            status_code=422)
    key = auth.client_key(request.scope)
    wait = auth.retry_after(key)
    if wait > 0:
        return JSONResponse({"detail": "Too many attempts; wait and try again"},
                            status_code=429, headers={"Retry-After": str(math.ceil(wait))})
    if auth.password_state() != "set":
        return JSONResponse({"detail": "No password is set (set one with the password CLI)"},
                            status_code=409)
    auth.begin_attempt(key)
    epoch = None
    try:
        epoch = await auth.verify_password(password)
    finally:
        count = auth.end_attempt(key, epoch is not None)
    if epoch is None:
        logger.warning("App login failed from %s (%d in a row)", key, count)
        return JSONResponse({"detail": "Wrong password"}, status_code=401)
    try:
        session_id, expires = await auth.create_session(
            epoch, replaces=request.cookies.get(auth.COOKIE))
    except Exception:  # noqa: BLE001 - e.g. a long DB write lock
        logger.warning("App login from %s: the session couldn't be saved (DB busy)", key)
        return _busy()
    logger.info("App login from %s", key)
    response = Response(status_code=204)
    response.set_cookie(auth.COOKIE, session_id, max_age=auth.ABSOLUTE_SECONDS, path="/",
                        httponly=True, samesite="strict", secure=_secure(request))
    return response


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    try:
        await auth.delete_session(request.cookies.get(auth.COOKIE))
    except Exception:  # noqa: BLE001 - e.g. a long DB write lock
        # Keep the cookie: the browser's retry must carry it, so the row really goes.
        logger.warning("App logout: the session couldn't be deleted (DB busy); the "
                       "browser keeps its cookie to retry")
        return _busy()
    response = Response(status_code=204)
    response.delete_cookie(auth.COOKIE, path="/", httponly=True, samesite="strict",
                           secure=_secure(request))
    return response
