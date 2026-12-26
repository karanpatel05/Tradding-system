"""The shared, kept-alive Alpaca HTTP client (ADR-0014 step 1): one client per event
loop reused across requests, a fresh one after close or when httpx.AsyncClient is
replaced, closed at shutdown; request semantics unchanged."""
import asyncio

import httpx
import pytest

from app.broker import alpaca_client as ac
from app.config import get_settings

REAL_TRANSPORT = httpx.AsyncHTTPTransport          # before conftest's offline stand-in

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")


_REAL = httpx.AsyncClient


def _mock(monkeypatch, handler, built):
    def factory(*a, **kw):
        built.append(kw)
        kw["transport"] = httpx.MockTransport(handler)
        return _REAL(*a, **kw)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)


def test_one_client_is_reused_across_requests_on_a_loop(monkeypatch):
    built, seen = [], []

    def handler(req):
        seen.append((req.method, req.url.path, req.headers["APCA-API-KEY-ID"]))
        return httpx.Response(200, json={"ok": True})
    _mock(monkeypatch, handler, built)

    async def go():
        for _ in range(5):
            assert await ac.request("GET", "/v2/account") == {"ok": True}
        await ac.request("POST", "/v2/orders", json={"x": 1})
        await ac.aclose()
    asyncio.run(go())
    assert len(built) == 1                                   # one client, six requests
    assert built[0]["timeout"] == ac._TIMEOUT and built[0]["limits"] == ac._LIMITS
    assert isinstance(built[0]["transport"], httpx.MockTransport)   # the seam overrides it
    assert seen[-1] == ("POST", "/v2/orders", "PK") and len(seen) == 6


def test_closed_client_is_replaced_and_close_is_idempotent(monkeypatch):
    built = []
    _mock(monkeypatch, lambda req: httpx.Response(200, json={}), built)

    async def go():
        await ac.request("GET", "/v2/account")
        await ac.aclose()
        await ac.aclose()                                    # twice is fine
        await ac.request("GET", "/v2/account")               # reopens
        await ac.aclose()
    asyncio.run(go())
    assert len(built) == 2


def test_a_replaced_factory_gets_a_new_client(monkeypatch):
    """Tests swap httpx.AsyncClient for mock transports mid-run: never reuse the old one."""
    first, second = [], []

    async def go():
        _mock(monkeypatch, lambda req: httpx.Response(200, json={"n": 1}), first)
        assert await ac.request("GET", "/v2/account") == {"n": 1}
        _mock(monkeypatch, lambda req: httpx.Response(200, json={"n": 2}), second)
        assert await ac.request("GET", "/v2/account") == {"n": 2}
        await ac.aclose()
    asyncio.run(go())
    assert len(first) == len(second) == 1


def test_each_event_loop_gets_its_own_client(monkeypatch):
    built = []
    _mock(monkeypatch, lambda req: httpx.Response(200, json={}), built)
    for _ in range(2):
        asyncio.run(ac.request("GET", "/v2/account"))
    assert len(built) == 2                                   # a client is loop-bound


def test_errors_and_write_lock_are_unchanged(monkeypatch):
    built = []
    _mock(monkeypatch, lambda req: httpx.Response(422, json={"message": "bad qty"}), built)

    async def go():
        with pytest.raises(ac.AlpacaError) as ei:
            await ac.request("POST", "/v2/orders", json={})
        assert ei.value.status == 422 and "bad qty" in ei.value.message
        monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
        with pytest.raises(ac.PaperLockError):
            await ac.request("POST", "/v2/orders", json={})
        await ac.aclose()
    asyncio.run(go())


def test_transport_errors_still_raise(monkeypatch):
    built = []

    def down(req):
        raise httpx.ConnectError("refused", request=req)
    _mock(monkeypatch, down, built)

    async def go():
        with pytest.raises(httpx.ConnectError):
            await ac.request("GET", "/v2/account")
        await ac.aclose()
    asyncio.run(go())


def test_the_real_transport_retries_connects_only_once(monkeypatch):
    """One connection-establishment retry (safe for POSTs); the pool limits apply."""
    monkeypatch.setattr(ac.httpx, "AsyncClient", _REAL)
    monkeypatch.setattr(ac.httpx, "AsyncHTTPTransport", REAL_TRANSPORT)     # nothing is sent

    async def go():
        client = ac._client()
        pool = client._transport._pool
        assert pool._retries == ac._CONNECT_RETRIES == 1
        assert pool._max_connections == 20 and pool._max_keepalive_connections == 10
        await ac.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("drop", [httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout])
def test_an_order_post_dropped_mid_send_is_unknown_state_never_resent(monkeypatch, drop):
    """ADR-0010 condition 3: a POST that fails after it may have reached Alpaca (a reused
    keep-alive socket the server just closed, a read error or timeout) is an uncertain
    write: unknown_state with the same ref, sent exactly once, never a rejection."""
    from app.broker import orders
    posts = []

    def handler(req):
        if req.method == "POST":
            posts.append(req)
            raise drop("server dropped the connection", request=req)
        return httpx.Response(200, json={})
    _mock(monkeypatch, handler, [])

    async def go():
        out = await orders._transmit_order({"symbol": "QQQ", "qty": "1"}, "ref-1", "test")
        await ac.aclose()
        return out
    out = asyncio.run(go())
    assert out["transmitted"] is False and out["unknown_state"] is True and out["ref"] == "ref-1"
    assert "http_status" not in out                    # not a definite rejection
    assert len(posts) == 1                             # never resent by the client
