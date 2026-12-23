from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.routers import iron_fly


@pytest.mark.parametrize(("headers", "expected_status"), [
    ({"Origin": "http://127.0.0.1:8000"}, 200),
    ({"Origin": "http://localhost:5173"}, 200),
    # Behind Caddy, uvicorn (--forwarded-allow-ips naming the proxy) sets the scheme to
    # https: modelled with an https base URL. A raw X-Forwarded-Proto from a peer that
    # isn't a trusted proxy counts for nothing (ADR-0023).
    ({"Host": "trading.example.test", "Origin": "https://trading.example.test",
      "X-Forwarded-Host": "trading.example.test", "X-Forwarded-Proto": "https",
      "_scheme": "https"}, 200),
    ({"Host": "trading.example.test", "Origin": "https://trading.example.test",
      "X-Forwarded-Proto": "https"}, 403),
    ({"Origin": "https://unrelated.example.test"}, 403),
    ({"Origin": "null"}, 403),
    # A DNS-rebinding page: Origin matches its own Host, so only the Host guard stops it.
    ({"Host": "evil.example:8000", "Origin": "http://evil.example:8000"}, 400),
])
def test_clear_halt_checks_browser_origin_before_acting(monkeypatch, headers, expected_status):
    clear_halt = AsyncMock(return_value=True)
    log_event = AsyncMock()
    monkeypatch.setattr(iron_fly.store, "clear_halt", clear_halt)
    monkeypatch.setattr(iron_fly, "log_event", log_event)
    monkeypatch.setattr(get_settings(), "allowed_hosts", "testserver,trading.example.test")
    headers = dict(headers)
    scheme = headers.pop("_scheme", "http")
    client = TestClient(app, base_url=f"{scheme}://127.0.0.1:8000")
    response = client.post("/api/strategies/xsp_iron_fly/clear-halt", headers=headers)
    assert response.status_code == expected_status
    if expected_status != 200:
        clear_halt.assert_not_awaited()
        log_event.assert_not_awaited()
    else:
        assert response.json() == {"cleared": True}
        clear_halt.assert_awaited_once_with(key="xsp_iron_fly")
        log_event.assert_awaited_once()
