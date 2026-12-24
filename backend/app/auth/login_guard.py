"""Require the app login on every route and the WebSocket (ADR-0023).

Order (outermost first): the Host guard, CORS, this guard, the observer check, the
origin check, the routes. When no login is required (paper mode, no password) it lets
everything through unchanged.

When one is required:

* open: ``GET /health``, ``GET /api/session``, ``POST /api/session/login`` and
  ``/logout``, and the built frontend (``/assets``, the SPA page), so the login screen
  can load;
* everything else needs a valid session cookie, else 401 (the WebSocket is accepted and
  then closed with 4401);
* a mutating request (and the login POST) and the WebSocket upgrade must also come from
  this app's own origin: ``Origin`` (or ``Referer``) must name the request's Host or a
  configured CORS origin, else 403 (the WebSocket: close 4403). SameSite ignores ports,
  so another app on this host would otherwise count as same-site;
* ``X-Refresher-Token`` is accepted only on ``GET /api/market/bars`` and
  ``X-Monitor-Token`` only on the exact ``MONITOR_ROUTES`` (rate-limited); a valid
  token anywhere else gets 403, a wrong one 401. Neither works on the WebSocket.

An open WebSocket is re-checked every ``WS_RECHECK_SECONDS`` and closed with 4401 once
its session ends (logout, a password change, expiry). Sessions are cached for 10 s per
process, so a logout in another process takes effect here within about 10 s.

No loopback exemption: the LAN proxy forwards from 127.0.0.1.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import session as auth

logger = logging.getLogger(__name__)
WS_RECHECK_SECONDS = 30.0

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_ROUTES = frozenset({
    ("GET", "/health"), ("HEAD", "/health"),
    ("GET", "/api/session"),
    ("POST", "/api/session/login"),
    ("POST", "/api/session/logout"),
})
FRONTEND_ROUTE_NAMES = frozenset({"spa_index", "assets"})   # app/static.py


def _cookie(scope: Scope, name: str) -> str | None:
    """The same lenient parser as ``request.cookies``: a neighbour app's odd cookie on
    this host (cookies ignore ports) must never hide the session cookie."""
    from starlette.requests import cookie_parser
    raw = auth._header(scope, b"cookie")
    return cookie_parser(raw).get(name) if raw else None


def match_route(scope: Scope) -> tuple[object | None, dict]:
    """The route the router will pick for this request, and its path params. A route
    that matches the path but not the method (PARTIAL) counts too, so a wrong-method
    request is still treated as that route (and refused, not opened)."""
    app = scope.get("app")
    router = getattr(app, "router", None)
    partial: tuple[object | None, dict] = (None, {})
    for route in getattr(router, "routes", []):
        match, child = route.matches(scope)
        if match == Match.FULL:
            return route, child.get("path_params", {})
        if match == Match.PARTIAL and partial[0] is None:
            partial = (route, child.get("path_params", {}))
    return partial


def origin_ok(scope: Scope) -> bool:
    """Origin (else Referer) names this request's Host, or a configured CORS origin."""
    origin = auth._header(scope, b"origin")
    if not origin or origin == "null":
        origin = auth._header(scope, b"referer")
    if not origin:
        return False
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
        return False
    host = (auth._header(scope, b"host") or "").strip().lower()
    web = {"ws": "http", "wss": "https"}
    expected = auth.request_scheme(scope)
    if host and parts.netloc.lower() == host and web.get(parts.scheme, parts.scheme) == expected:
        return True
    from app.config import get_settings
    return f"{parts.scheme}://{parts.netloc}".lower() in {
        o.rstrip("/").lower() for o in get_settings().cors_origin_list}


async def _deny(scope: Scope, receive: Receive, send: Send, status: int, detail: str,
                headers: dict | None = None) -> None:
    await JSONResponse({"detail": detail}, status_code=status, headers=headers)(
        scope, receive, send)


async def _close_ws(receive: Receive, send: Send, code: int) -> None:
    """Accept, then close with an app code the frontend can read (4401 / 4403)."""
    message = await receive()
    if message.get("type") != "websocket.connect":
        return
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": code})


class AppLoginMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket") or not auth.auth_required():
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await self._websocket(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method == "OPTIONS" and auth._header(scope, b"access-control-request-method"):
            await self.app(scope, receive, send)  # a CORS preflight (CORSMiddleware answers)
            return
        route, params = match_route(scope)
        template = getattr(route, "path", None)
        if route is None or getattr(route, "name", None) in FRONTEND_ROUTE_NAMES \
                or (method, template) in PUBLIC_ROUTES:
            if method not in SAFE_METHODS and route is not None and not origin_ok(scope):
                await _deny(scope, receive, send, 403, "Untrusted request origin")
                return
            await self.app(scope, receive, send)
            return

        refresher = auth._header(scope, auth.REFRESHER_HEADER.encode())
        monitor = auth._header(scope, auth.MONITOR_HEADER.encode())
        if refresher is not None or monitor is not None:
            await self._token(scope, receive, send, method, template, params,
                              refresher, monitor)
            return

        try:
            info = await auth.validate_session(_cookie(scope, auth.COOKIE))
        except auth.SessionStoreBusy:
            await _deny(scope, receive, send, 503, "The login check is busy; try again",
                        headers={"Retry-After": "1"})
            return
        if info is None:
            await _deny(scope, receive, send, 401, "Login required")
            return
        if method not in SAFE_METHODS and not origin_ok(scope):
            await _deny(scope, receive, send, 403, "Untrusted request origin")
            return
        await self.app(scope, receive, send)

    async def _token(self, scope, receive, send, method, template, params,
                     refresher, monitor) -> None:
        if refresher is not None and monitor is not None:
            await _deny(scope, receive, send, 403, "One token per request")
            return
        if refresher is not None:
            if not auth.token_matches(auth.REFRESHER_TOKEN_FILE, refresher):
                await _deny(scope, receive, send, 401, "Login required")
                return
            if method != "GET" or template not in auth.REFRESHER_ROUTES:
                await _deny(scope, receive, send, 403, "Not allowed with this token")
                return
            await self.app(scope, receive, send)
            return
        if not auth.token_matches(auth.MONITOR_TOKEN_FILE, monitor):
            await _deny(scope, receive, send, 401, "Login required")
            return
        if (method != "GET" or template not in auth.MONITOR_ROUTES
                or ("key" in params and params["key"] not in auth.MONITOR_KEYS)):
            await _deny(scope, receive, send, 403, "Not allowed with this token")
            return
        wait = auth.monitor_rate_wait()
        if wait > 0:
            await _deny(scope, receive, send, 429, "Monitor rate limit",
                        headers={"Retry-After": str(math.ceil(wait))})
            return
        token = auth.monitor_request.set(True)        # read-only: no cache writes
        try:
            await self.app(scope, receive, send)
        finally:
            auth.monitor_request.reset(token)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (auth._header(scope, auth.MONITOR_HEADER.encode()) is not None
                or auth._header(scope, auth.REFRESHER_HEADER.encode()) is not None):
            await _close_ws(receive, send, 4403)
            return
        if not origin_ok(scope):
            await _close_ws(receive, send, 4403)
            return
        sid = _cookie(scope, auth.COOKIE)
        try:
            info = await auth.validate_session(sid)
        except auth.SessionStoreBusy:
            await _close_ws(receive, send, 1013)      # "try again later"
            return
        if info is None:
            await _close_ws(receive, send, 4401)
            return
        await _watched(self.app, scope, receive, send, sid, info.expires_at)


async def _recheck(sid: str | None) -> tuple[int | None, float | None]:
    """(close code or None, the session's latest expiry if read)."""
    try:
        info = await auth.validate_session(sid)
    except auth.SessionStoreBusy:
        return 1013, None   # the DB has been unreadable past the session's grace: retry
    return (4401, None) if info is None else (None, info.expires_at)


async def _watched(app: ASGIApp, scope: Scope, receive: Receive, send: Send,
                   sid: str | None, expires_at: float) -> None:
    """Run the WebSocket app; close it with 4401 once its session ends (and at its
    expiry whatever the DB says), or 1013 once the DB stays unreadable too long."""
    import time
    state = {"accepted": False, "closed": False, "expires_at": expires_at}

    async def guarded_send(message) -> None:
        if state["closed"]:
            raise RuntimeError("the WebSocket was closed: the login ended")
        if message.get("type") == "websocket.accept":
            state["accepted"] = True
        elif message.get("type") == "websocket.close":
            state["closed"] = True
        await send(message)

    async def watch() -> None:
        while True:
            await asyncio.sleep(max(0.0, min(WS_RECHECK_SECONDS,
                                             state["expires_at"] - time.time())))
            if state["closed"]:
                return
            if time.time() >= state["expires_at"]:
                code = 4401                         # expired: no DB answer needed
            else:
                code, expiry = await _recheck(sid)
                if expiry is not None:
                    state["expires_at"] = expiry
            if code is not None:
                logger.info("Closing a WebSocket (%d): its login ended or can't be checked",
                            code)
                if state["accepted"] and not state["closed"]:
                    state["closed"] = True
                    with contextlib.suppress(Exception):
                        await send({"type": "websocket.close", "code": code})
                return

    app_task = asyncio.ensure_future(app(scope, receive, guarded_send))
    watcher = asyncio.ensure_future(watch())
    try:
        done, _ = await asyncio.wait({app_task, watcher},
                                     return_when=asyncio.FIRST_COMPLETED)
        if app_task not in done:
            app_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await app_task
    finally:
        for task in (watcher, app_task):
            if not task.done():
                task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
