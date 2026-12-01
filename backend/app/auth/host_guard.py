"""Refuse requests addressed to an unknown Host name (DNS-rebinding guard).

A DNS-rebinding page is served under the attacker's own DNS name, later re-pointed at
this machine. The browser then treats the app as same-origin with the attacker's page:
it sends ``Host: evil.example`` and ``Origin: http://evil.example``, so origin checks
pass and CORS never applies. The attacker's name is the one thing it cannot hide, so the
Host header is checked against names that can only mean this server:

* an IP literal (LAN access by address: a rebinding page never has one as its Host);
* ``localhost`` and ``*.localhost``;
* ``*.local`` (this Mac's mDNS name on the LAN; public DNS cannot serve it);
* the names in ``ALLOWED_HOSTS`` (comma-separated; the hosted stack passes its
  ``SITE_ADDRESS``). ``*`` turns the check off.

Runs for HTTP and WebSocket requests, before any route.
"""
from __future__ import annotations

import ipaddress
import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings

_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def _host_name(host: str) -> str | None:
    """The bare, lower-case name or address from a Host header value, or None."""
    host = host.strip().lower()
    if host.startswith("["):                       # [v6]:port
        end = host.find("]")
        if end < 0:
            return None
        return host[1:end]
    if host.count(":") > 1:                        # bare v6 address
        return host
    return host.split(":", 1)[0].rstrip(".")


def allowed_host_names(raw: str) -> set[str]:
    """Parse ALLOWED_HOSTS: names, or site addresses like ``https://host:443/``."""
    out: set[str] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if item == "*":
            out.add("*")
            continue
        item = re.sub(r"^[a-z][a-z0-9+.-]*://", "", item, flags=re.I).split("/", 1)[0]
        name = _host_name(item)
        if name:
            out.add(name)
    return out


def host_allowed(host: str, allowed: set[str]) -> bool:
    if "*" in allowed:
        return True
    name = _host_name(host)
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if not _NAME.match(name):
        return False
    if name == "localhost" or name.endswith((".localhost", ".local")):
        return True
    return name in allowed


class HostGuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = ""
        for key, value in scope.get("headers") or []:
            if key == b"host":
                host = value.decode("latin-1")
                break
        if host_allowed(host, allowed_host_names(get_settings().allowed_hosts)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse({"detail": "Untrusted Host header"}, status_code=400)(
            scope, receive, send)
