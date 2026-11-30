"""The Host allowlist that stops DNS rebinding.

A rebinding page is served under the attacker's own DNS name, so the browser sends
that name as Host (and as Origin, which then "matches"). Requests addressed to an IP
literal, localhost, a .local mDNS name or a configured ALLOWED_HOSTS name pass; any
other public name is refused before a route runs."""
import pytest
from fastapi.testclient import TestClient

from app.auth.host_guard import allowed_host_names, host_allowed
from app.config import get_settings
from app.main import app


@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.0.0.1:8765", "192.168.1.23:8765", "[::1]:8765", "::1",
    "localhost", "localhost:5173", "app.localhost", "Karans-MacBook.local:8765",
    "LOCALHOST", "trading.example.test", "trading.example.test:443",
])
def test_allowed_hosts(host):
    assert host_allowed(host, {"trading.example.test"})


@pytest.mark.parametrize("host", [
    "", "evil.example", "evil.example:8765", "127.0.0.1.evil.example",
    "localhost.evil.example", "trading.example.test.evil.example", "[::1", "a b",
])
def test_refused_hosts(host):
    assert not host_allowed(host, {"trading.example.test"})


def test_wildcard_turns_the_check_off():
    assert host_allowed("anything.example", {"*"})


def test_allowed_host_names_parses_site_addresses():
    assert allowed_host_names("https://Trading.Example.Test:443/, other.test ,:443") == {
        "trading.example.test", "other.test"}


@pytest.fixture
def allow(monkeypatch):
    def _set(value: str) -> None:
        monkeypatch.setattr(get_settings(), "allowed_hosts", value)
    return _set


def test_rebinding_host_is_refused_before_the_route(allow):
    allow("testserver")
    client = TestClient(app, base_url="http://evil.example:8765")
    r = client.get("/health")
    assert r.status_code == 400
    assert r.json() == {"detail": "Untrusted Host header"}


def test_ip_and_configured_hosts_reach_the_route(allow):
    allow("trading.example.test")
    for base in ("http://192.168.1.23:8765", "http://localhost:8765",
                 "https://trading.example.test"):
        assert TestClient(app, base_url=base).get("/health").status_code == 200


def test_rebinding_websocket_is_refused(allow):
    allow("")
    client = TestClient(app, base_url="http://evil.example:8765")
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/market?symbols=SPY"):
            pass
