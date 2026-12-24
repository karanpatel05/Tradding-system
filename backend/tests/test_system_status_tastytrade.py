"""/api/system/status carries the Tastytrade connection state, from the cache only (for
TRADING MONITOR's pre-open check with the read-only monitor token)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.broker import status as st

GRANT = ("rejected: Couldn't parse response: {'error_code': 'invalid_grant', "
         "'error_description': 'Grant revoked'}")


def _get():
    from app.main import app
    return TestClient(app).get("/api/system/status").json()["tastytrade"]


def test_connected(monkeypatch):
    monkeypatch.setitem(st._cache, "result", "ok")
    assert _get() == {"connected": True, "conn_state": "ready"}


def test_rejected_shows_the_cached_reason(monkeypatch):
    monkeypatch.setitem(st._cache, "result", GRANT)
    body = _get()
    assert body["connected"] is False and body["conn_state"] == "disconnected"
    assert "Grant revoked" in body["detail"]


def test_not_configured(monkeypatch):
    monkeypatch.setitem(st._cache, "result", None)
    monkeypatch.setitem(st._cache, "at", 1.0)            # a probe has run
    assert _get()["detail"] == "not configured"


def test_it_never_probes_or_refreshes(monkeypatch):
    calls = []

    async def probe(*a, **k):
        calls.append(1)

    def ensure(*a, **k):
        calls.append(2)
    monkeypatch.setattr(st, "probe", probe)
    monkeypatch.setattr(st, "_do_probe", probe)
    monkeypatch.setattr(st, "_ensure_task", ensure)
    monkeypatch.setitem(st._cache, "result", GRANT)
    _get()
    assert calls == []
