"""Low-level Alpaca HTTP client. Writes are hard-locked to the account mode's host
(``account_mode``: the paper host unless ALPACA_ACCOUNT_MODE=live); app-placed orders carry
a `tsys-` client_order_id prefix so they can be told apart from others on the shared
account. Keys are only ever sent as request headers — never logged or returned."""
from __future__ import annotations

import asyncio
import time
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import get_settings

PAPER_HOST = "paper-api.alpaca.markets"
TAG_PREFIX = "tsys-"
_MAX_COID = 48
# One shared client per event loop (ADR-0014 step 1): connections are kept alive and
# reused, so an order call no longer pays a fresh TCP + TLS handshake (~190 ms from the
# Mac) every time. Same overall 8 s budget per request as before; connecting is capped
# lower so a dead network fails fast. Idle connections are dropped after 30 s, well
# inside Alpaca's idle timeout, so a reused socket is rarely stale; a send that still
# fails surfaces as an httpx error exactly as before (orders: unknown_state, same ref).
_TIMEOUT = httpx.Timeout(8.0, connect=5.0)
_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10,
                       keepalive_expiry=30.0)
# httpx's transport retries cover connection ESTABLISHMENT only (connect errors and
# timeouts, before any byte of the request is sent), so one retry is safe for POSTs:
# a fresh socket after a stale/refused one. A request that fails after it may have been
# sent (dropped mid-send, read error, read timeout) is never retried here: it raises,
# and orders._transmit_order reports unknown_state and resolves it by client id.
_CONNECT_RETRIES = 1
# loop -> (the httpx.AsyncClient factory it was built with, the client). Keyed by the
# loop because an httpx client is bound to the loop it first ran on; the factory is
# kept so a replaced httpx.AsyncClient (tests' mock transports) gets a fresh client.
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[Any, httpx.AsyncClient]]" = \
    weakref.WeakKeyDictionary()


class PaperLockError(Exception):
    """Raised when a write would go to anything other than the Alpaca paper host."""


class TraderLockError(PaperLockError):
    """Raised for any write while another backend holds the single-trader lock
    (observer mode). A PaperLockError subclass, so every write path that refuses on the
    paper lock refuses on this too."""


class NotArmedError(PaperLockError):
    """Raised for any write from a process that isn't armed (ADR-0029): a test, a preview,
    a script, a backend started by hand. A PaperLockError subclass, as above."""


class AlpacaError(Exception):
    """``from_alpaca``: the error body had Alpaca's own shape (JSON with a ``message`` or
    ``code``), so it is Alpaca's answer and not, say, a hotel login page's or a proxy's."""

    def __init__(self, status: int, message: str, *, from_alpaca: bool = False):
        super().__init__(f"Alpaca HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.from_alpaca = from_alpaca


def base_url() -> str:
    """The account's URL, scheme+host (no trailing slash or /v2). Live mode derives it
    (https://api.alpaca.markets); paper keeps the configured value (default the paper
    host), so a mode left unset behaves exactly as before."""
    from app.broker import account_mode
    if account_mode.is_live():
        return account_mode.live_base_url()
    raw = get_settings().apca_api_base_url.strip().rstrip("/")
    if raw.endswith("/v2"):
        raw = raw[: -len("/v2")]
    return raw.rstrip("/")


def is_expected_url(url: str) -> bool:
    """The write lock's rule: https://<the account mode's host> exactly."""
    from app.broker import account_mode
    return account_mode.is_expected_url(url)


def is_paper_url(url: str) -> bool:
    """True only for https://paper-api.alpaca.markets exactly: https scheme, that exact
    host, no userinfo, default port. Shared by the write lock and the status chip."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and u.hostname == PAPER_HOST
            and u.username is None and u.password is None and port in (None, 443))


def trading_base() -> str:
    """The base URL for a write. The one gate in front of every POST and DELETE."""
    from app.engine import order_arming, trader_lock
    if trader_lock.is_observer():
        raise TraderLockError(trader_lock.detail())
    if (why := order_arming.block_reason()) is not None:
        raise NotArmedError(why)
    base = base_url()
    if not is_expected_url(base):
        from app.broker import account_mode
        raise PaperLockError(f"writes are locked to https://{account_mode.expected_host()} "
                             f"({account_mode.mode()} mode)")
    return base


def configured() -> bool:
    """The keys for the account mode are set (live mode: the live keys only, never a
    fallback to the paper ones)."""
    from app.broker import account_mode
    if account_mode.mode() == "invalid":
        return False
    if account_mode.is_live():
        return account_mode.live_keys_set()
    s = get_settings()
    return bool(s.apca_api_key_id.strip() and s.apca_api_secret_key.strip())


def headers() -> dict[str, str]:
    from app.broker import account_mode
    if account_mode.is_live():
        key_id, secret, _ = account_mode.live_keys()
        return {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
    s = get_settings()
    return {"APCA-API-KEY-ID": s.apca_api_key_id.strip(),
            "APCA-API-SECRET-KEY": s.apca_api_secret_key.strip()}


def _client() -> httpx.AsyncClient:
    """This event loop's shared Alpaca client, created on first use (or again after
    it was closed, or when httpx.AsyncClient was replaced)."""
    loop = asyncio.get_running_loop()
    factory = httpx.AsyncClient
    entry = _clients.get(loop)
    if entry is not None and entry[0] is factory and not entry[1].is_closed:
        return entry[1]
    client = factory(timeout=_TIMEOUT, limits=_LIMITS,
                     transport=httpx.AsyncHTTPTransport(retries=_CONNECT_RETRIES,
                                                        limits=_LIMITS))
    _clients[loop] = (factory, client)
    return client


async def aclose() -> None:
    """Close this event loop's shared client (app shutdown). Safe to call twice; the
    next request opens a new one."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _clients.pop(loop, None)
    if entry is not None and not entry[1].is_closed:
        await entry[1].aclose()


async def request(method: str, path: str, *, params: dict | None = None,
                  json: dict | None = None, write: bool = False,
                  auth: dict | None = None) -> Any:
    """Any non-GET is a write (paper-locked) whatever `write` says; `path` must be an
    Alpaca /v2/ path so it can never redirect the request to another host. ``auth``:
    explicit key headers (only the morning key rotation check uses it, a GET)."""
    if not path.startswith("/v2/"):
        raise ValueError(f"Alpaca path must start with /v2/: {path!r}")
    write = write or method.upper() != "GET"
    if auth is not None and write:
        raise ValueError("explicit auth headers are for reads only")
    base = trading_base() if write else base_url()
    if not write and not is_expected_url(base):
        # Reads too: never send this mode's keys to another account's host (paper keys
        # to the live host, or the reverse).
        from app.broker import account_mode
        raise PaperLockError(f"reads are locked to https://{account_mode.expected_host()} "
                             f"({account_mode.mode()} mode)")
    from app.broker import latency
    started = time.monotonic()
    try:
        r = await _client().request(method, f"{base}{path}", params=params, json=json,
                                    headers=auth if auth is not None else headers())
    except Exception:
        latency.on_http(method, path, (time.monotonic() - started) * 1000.0, None)
        raise
    ms = (time.monotonic() - started) * 1000.0
    latency.on_http(method, path, ms, r.status_code)
    if not 200 <= r.status_code < 300:
        msg, ours = r.text, False
        try:
            body = r.json()
            # A plain text or list that merely contains the word isn't Alpaca's shape.
            if isinstance(body, dict):
                ours = "message" in body or "code" in body
                msg = str(body.get("message") or r.text)
        except Exception:  # noqa: BLE001 - non-JSON error body
            pass
        raise AlpacaError(r.status_code, msg[:300], from_alpaca=ours)
    if r.status_code == 204 or not r.content:
        return None
    data = r.json()
    if method.upper() == "GET" and path.startswith("/v2/orders"):
        latency.on_order_read(data, ms)          # measurement only
    return data


def tag(ref: str) -> str:
    return (TAG_PREFIX + ref)[:_MAX_COID]


def is_app_owned(client_order_id: str | None) -> bool:
    return bool(client_order_id) and client_order_id.startswith(TAG_PREFIX)


def occ_unpadded(symbol: str) -> str:
    return symbol.replace(" ", "")
