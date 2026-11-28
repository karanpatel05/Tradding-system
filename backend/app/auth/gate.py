"""Tastytrade connection readiness for the WebSocket handshake."""

from __future__ import annotations

from app.auth.manager import session_manager

# Retained for import compatibility with the WS handshake; no longer used to gate.
APP_SESSION_COOKIE = "ts_session"


def is_authenticated(app_session_id: str | None = None) -> bool:
    """Pure BROKER-readiness check (not a caller check). Used by the WS handshake and
    snapshot fetchers. The ``app_session_id`` argument is ignored (kept for call-site
    compatibility) — it reports 'does the Tastytrade OAuth pair verify?'."""
    return session_manager.is_authenticated()
