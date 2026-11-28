"""Broker connection status follows the cached Tastytrade OAuth probe."""

from app.auth.manager import session_manager
from app.broker import status as st


def test_is_authenticated_tracks_probe_cache(monkeypatch):
    monkeypatch.setattr(st, "_cache", {"result": None, "at": 0.0})
    assert session_manager.is_authenticated() is False
    monkeypatch.setattr(st, "_cache", {"result": "ok", "at": 1e9})
    assert session_manager.is_authenticated() is True
