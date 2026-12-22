"""Require the app login on every route and the WebSocket (ADR-0023).

Runs right after the Host guard, before CORS, the origin check and any route. When no
login is required (paper mode, no password) it lets everything through unchanged.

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

No loopback exemption: the LAN proxy forwards from 127.0.0.1.
"""
from __future__ import annotations

import math
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import session as auth

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_ROUTES = frozenset({
    ("GET", "/health"), ("HEAD", "/health"),
    ("GET", "/api/session"),
    ("POST", "/api/session/login"),
    ("POST", "/api/session/logout"),
})
FRONTEND_ROUTE_NAMES = frozenset({"spa_index", "assets"})   # app/static.py


def _cookie(scope: Scope, name: str) -> str | None:
    from http.cookies import CookieError, SimpleCookie
    raw = auth._header(scope, b"cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel else None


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
    if host and parts.netloc.lower() == host:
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
        if method == "OPTIONS":                   # CORS preflight (CORSMiddleware answers)
            await self.app(scope, receive, send)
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

        info = await auth.validate_session(_cookie(scope, auth.COOKIE))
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
        await self.app(scope, receive, send)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (auth._header(scope, auth.MONITOR_HEADER.encode()) is not None
                or auth._header(scope, auth.REFRESHER_HEADER.encode()) is not None):
            await _close_ws(receive, send, 4403)
            return
        if not origin_ok(scope):
            await _close_ws(receive, send, 4403)
            return
        if await auth.validate_session(_cookie(scope, auth.COOKIE)) is None:
            await _close_ws(receive, send, 4401)
            return
        await self.app(scope, receive, send)
