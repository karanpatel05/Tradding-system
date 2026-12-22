"""ADR-0023: the app password login (and #177's monitor token).

Every secret here is made up in a temp secrets folder (conftest's _isolate_app_login).
No test opens a network connection: ``_no_network`` refuses every socket connect.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route
from starlette.websockets import WebSocketDisconnect

from app.auth import login_guard
from app.auth import session as auth

PASSWORD = "correct horse battery staple"
ORIGIN = {"Origin": "http://testserver"}
PARAMS = {"key": "xsp_iron_fly", "day": "2026-12-21", "report_id": "r1",
          "filename": "summary.json"}


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "_SCRYPT_N", 2 ** 14)        # the lowest cost _parse allows


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("network is off in tests/test_app_login.py")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    from app.db.base import init_db
    asyncio.run(init_db())


@pytest.fixture
def app():
    from app.main import app
    return app


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def password():
    auth.set_password(PASSWORD)
    return PASSWORD


def login(client, password=PASSWORD, **headers) -> object:
    return client.post("/api/session/login", json={"password": password},
                       headers={**ORIGIN, **headers})


def fill(template: str, **over) -> str:
    values = {**PARAMS, **over}
    return re.sub(r"\{(\w+)(:[^}]*)?\}", lambda m: values.get(m.group(1), "x"), template)


def api_routes(app):
    """(method, template) for every registered HTTP route (the docs routes included)."""
    out = []
    for route in app.routes:
        if isinstance(route, (APIRoute, Route)) and not isinstance(route, Mount):
            if route.name in login_guard.FRONTEND_ROUTE_NAMES:
                continue
            for method in sorted(route.methods or ()):
                if method != "HEAD":
                    out.append((method, route.path))
    return out


def ws_routes(app):
    return [r.path for r in app.routes if isinstance(r, APIWebSocketRoute)]


def ws_close_code(client, path, **headers) -> int | None:
    try:
        with client.websocket_connect(path, headers=headers) as ws:
            ws.receive_text()
    except WebSocketDisconnect as exc:
        return exc.code
    return None


# --------------------------------------------------------------------------- modes

def test_paper_without_a_password_stays_open(client):
    assert client.get("/api/system/status").status_code == 200
    assert client.get("/api/session").json() == {
        "authenticated": False, "required": False, "password_set": False}


def test_paper_without_a_password_warns_at_startup(caplog):
    from app import main
    with caplog.at_level(logging.WARNING, logger="app.main"):
        assert main.warn_if_open() is True
    assert "No app password is set" in caplog.text
    auth.set_password(PASSWORD)
    caplog.clear()
    assert main.warn_if_open() is False and not caplog.text


def test_live_without_a_password_needs_a_login_and_the_trader_refuses(monkeypatch, client):
    from app.broker import account_mode
    monkeypatch.setattr(account_mode, "is_live", lambda: True)
    assert auth.auth_required()
    assert client.get("/api/system/status").status_code == 401
    assert client.get("/health").status_code == 200
    assert asyncio.run(account_mode.password_is_set()) is False
    assert client.post("/api/session/login", json={"password": "anything at all"},
                       headers=ORIGIN).status_code == 409


def test_a_set_password_counts_for_the_live_startup_check(password):
    from app.broker import account_mode
    assert asyncio.run(account_mode.password_is_set()) is True


def test_an_unsafe_password_file_fails_closed(client, password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    os.chmod(path, 0o644)
    assert auth.password_state() == "invalid"
    assert auth.password_is_set() is False                   # live refuses
    assert auth.auth_required() is True                      # paper doesn't open up
    assert client.get("/api/system/status").status_code == 401
    assert login(client).status_code == 409
    os.chmod(path, 0o600)
    path.write_text("{not json")
    assert auth.password_state() == "invalid"


def test_a_symlinked_password_file_is_refused(tmp_path, password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    real = tmp_path / "elsewhere.json"
    path.rename(real)
    path.symlink_to(real)
    assert auth.password_state() == "invalid"


def test_the_password_file_holds_only_a_scrypt_hash(password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    raw = path.read_text()
    assert PASSWORD not in raw
    assert json.loads(raw)["scheme"] == "scrypt"


def test_the_password_has_a_minimum_length():
    with pytest.raises(ValueError):
        auth.set_password("short")
    assert auth.password_state() == "unset"


# --------------------------------------------------------------------------- the walk

def test_every_route_and_the_websocket_need_a_login(app, client, password):
    """Enumerates every registered route: without a session each one is 401 (the
    WebSocket closes 4401), except the open ones."""
    walked = 0
    for method, template in api_routes(app):
        resp = client.request(method, fill(template), headers=ORIGIN)
        if (method, template) in login_guard.PUBLIC_ROUTES:
            assert resp.status_code != 401, (method, template)
            continue
        assert resp.status_code == 401, (method, template, resp.status_code)
        assert resp.json() == {"detail": "Login required"}
        walked += 1
    assert walked > 50
    for path in ws_routes(app):
        assert ws_close_code(client, path, **ORIGIN) == 4401, path
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 401


def test_the_open_routes_are_exactly_these():
    assert login_guard.PUBLIC_ROUTES == {
        ("GET", "/health"), ("HEAD", "/health"), ("GET", "/api/session"),
        ("POST", "/api/session/login"), ("POST", "/api/session/logout")}


def test_health_returns_only_status_trader_and_settings_writable(client, password):
    assert client.get("/health").json() == {
        "status": "ok", "trader": True, "settings_writable": False}


def test_no_loopback_bypass(app, password):
    for peer in ("127.0.0.1", "::1"):
        local = TestClient(app, client=(peer, 50000), raise_server_exceptions=False)
        assert local.get("/api/system/status").status_code == 401
        assert local.post("/api/kill", headers=ORIGIN).status_code == 401
        assert ws_close_code(local, "/ws", **ORIGIN) == 4401


def test_the_frontend_stays_open_so_the_login_screen_loads(tmp_path, password):
    from app.static import mount_frontend
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>login</html>")
    (dist / "assets" / "app.js").write_text("js")
    small = FastAPI()

    @small.get("/api/secret")
    async def secret():
        return {"ok": True}

    small.add_middleware(login_guard.AppLoginMiddleware)
    mount_frontend(small, str(dist))
    c = TestClient(small)
    assert c.get("/").text == "<html>login</html>"
    assert c.get("/strategies").text == "<html>login</html>"
    assert c.get("/assets/app.js").text == "js"
    assert c.get("/api/secret").status_code == 401


def test_the_frontend_never_serves_a_file_outside_dist(tmp_path):
    """A raw "/../x" path reaches the SPA route un-normalized (uvicorn passes it on)."""
    from app.static import mount_frontend
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("index")
    (tmp_path / "outside.txt").write_text("SECRET")
    small = FastAPI()
    mount_frontend(small, str(dist))

    async def get(path: str) -> bytes:
        sent = []
        scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
                 "query_string": b"", "headers": [(b"host", b"localhost")],
                 "root_path": "", "scheme": "http", "server": ("localhost", 80),
                 "client": ("1.2.3.4", 1), "http_version": "1.1"}

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)
        await small(scope, receive, send)
        return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")

    for path in ("/../outside.txt", "/x/../../outside.txt", "/./../outside.txt"):
        assert asyncio.run(get(path)) == b"index", path


# --------------------------------------------------------------------------- sessions

def test_login_sets_a_strict_httponly_cookie_and_opens_the_app(client, password):
    assert login(client, "wrong password!!").status_code == 401
    auth.reset_state()                                          # skip the backoff delay
    resp = login(client)
    assert resp.status_code == 204
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith(f"{auth.COOKIE}=")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Secure" not in cookie                               # plain http here
    assert client.get("/api/system/status").status_code == 200
    state = client.get("/api/session").json()
    assert state["authenticated"] is True and state["required"] is True
    assert state["password_set"] is True and "expires_at" in state
    assert client.post("/api/session/logout", headers=ORIGIN).status_code == 204
    assert client.get("/api/system/status").status_code == 401


def test_the_cookie_is_secure_over_https(app, password):
    c = TestClient(app, base_url="https://testserver")
    resp = c.post("/api/session/login", json={"password": PASSWORD},
                  headers={"Origin": "https://testserver"})
    assert resp.status_code == 204 and "Secure" in resp.headers["set-cookie"]


def test_the_session_id_rotates_at_login(client, password):
    login(client, Cookie=f"{auth.COOKIE}=planted-by-an-attacker")
    first = client.cookies.get(auth.COOKIE)
    assert first and first != "planted-by-an-attacker"
    login(client)
    second = client.cookies.get(auth.COOKIE)
    assert second != first
    assert asyncio.run(auth.validate_session(first)) is None    # the old one is gone
    assert asyncio.run(auth.validate_session("planted-by-an-attacker")) is None


def test_sessions_are_stored_hashed_and_survive_a_restart(client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    auth.reset_state()                                          # a new process
    assert client.get("/api/system/status").status_code == 200
    db = os.environ["DATABASE_URL"].split("///", 1)[1]
    with sqlite3.connect(db) as conn:
        ids = [r[0] for r in conn.execute("SELECT id_hash FROM app_sessions")]
    assert sid not in ids and auth._hash_id(sid) in ids


def test_a_password_change_ends_every_session(client, password):
    login(client)
    auth.set_password("a brand new password")
    assert client.get("/api/system/status").status_code == 401


def test_sessions_expire_idle_and_absolute(client, password):
    login(client)
    key = auth._hash_id(client.cookies.get(auth.COOKIE))
    db = os.environ["DATABASE_URL"].split("///", 1)[1]
    now = time.time()
    for created, seen in ((now - 3600, now - auth.IDLE_SECONDS - 5),
                          (now - auth.ABSOLUTE_SECONDS - 5, now - 10)):
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE app_sessions SET created_at=?, last_seen=? WHERE id_hash=?",
                         (created, seen, key))
        auth._session_cache.clear()
        assert client.get("/api/system/status").status_code == 401


# --------------------------------------------------------------------------- origin

def test_a_foreign_origin_is_refused_on_writes_login_and_the_websocket(client, password):
    assert login(client, Origin="http://evil.example").status_code == 403
    assert login(client, Origin="http://testserver:3000").status_code == 403   # PaperNest
    login(client)
    assert client.post("/api/kill", headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/kill").status_code == 403                # no Origin/Referer
    assert client.post("/api/kill",
                       headers={"Referer": "http://evil.example/x"}).status_code == 403
    assert ws_close_code(client, "/ws", Origin="http://evil.example") == 4403
    assert ws_close_code(client, "/ws") == 4403
    ok = client.put("/api/journal/day/2026-12-21/note", json={"note": "x"},
                    headers={"Referer": "http://testserver/journal"})
    assert ok.status_code not in (401, 403)


def test_a_configured_cors_origin_counts_as_ours(client, password):
    resp = login(client, Origin="http://localhost:5173")               # the Vite dev UI
    assert resp.status_code == 204
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_a_401_carries_cors_headers_for_the_dev_ui(client, password):
    resp = client.get("/api/system/status", headers={"Origin": "http://localhost:5173"})
    assert resp.status_code == 401
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"


# --------------------------------------------------------------------------- backoff

def test_the_client_key_trusts_x_forwarded_for_only_from_the_local_proxy():
    def scope(peer, xff=None):
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        return {"client": (peer, 1), "headers": headers}
    assert auth.client_key(scope("192.168.1.9", "10.0.0.1")) == "192.168.1.9"
    assert auth.client_key(scope("127.0.0.1")) == "127.0.0.1"
    # Apache appends the real peer: a forged entry on the left is ignored
    assert auth.client_key(scope("127.0.0.1", "100.64.0.7, 192.168.1.66")) == "192.168.1.66"


def test_a_failing_lan_client_never_delays_another_key(app, password):
    attacker = TestClient(app, client=("127.0.0.1", 1), raise_server_exceptions=False)
    lan = {"X-Forwarded-For": "100.64.0.7, 192.168.1.66"}      # forged "Tailscale" entry
    assert login(attacker, "wrong password!!", **lan).status_code == 401
    assert login(attacker, "wrong password!!", **lan).status_code == 429
    assert login(attacker, PASSWORD, **lan).status_code == 429      # even the right one
    user = TestClient(app, client=("100.64.0.7", 1), raise_server_exceptions=False)
    assert login(user).status_code == 204                        # the user's Tailscale


def test_the_backoff_doubles_caps_at_30s_and_never_locks_out(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock[0])
    waits = []
    for _ in range(12):
        auth.begin_attempt("k")
        auth.end_attempt("k", ok=False)
        waits.append(auth.retry_after("k"))
        clock[0] += waits[-1]
        assert auth.retry_after("k") == 0                       # never a lockout
    assert waits[:6] == [1, 2, 4, 8, 16, 30] and max(waits) == 30


def test_repeated_failures_alert(monkeypatch, app, password):
    sent = []

    async def fake_alert(kind, message, data=None):
        sent.append((kind, message))
    from app.services import alerts
    monkeypatch.setattr(alerts, "send_alert", fake_alert)
    c = TestClient(app, client=("192.168.1.66", 1), raise_server_exceptions=False)
    for _ in range(auth._ALERT_AT):
        auth._failures.get("192.168.1.66") and setattr(
            auth._failures["192.168.1.66"], "until", 0)
        assert login(c, "wrong password!!").status_code == 401
    assert sent and sent[0][0] == "login_failures" and "192.168.1.66" in sent[0][1]


# --------------------------------------------------------------------------- tokens

def _token(name: str) -> str:
    auth.install_token(name)
    return (auth.secrets_dir() / name).read_text().strip()


def test_the_refresher_token_works_only_on_market_bars(app, client, password):
    token = _token(auth.REFRESHER_TOKEN_FILE)
    head = {auth.REFRESHER_HEADER: token}
    bars = client.get("/api/market/bars?symbol=XSP&interval=5m", headers=head)
    assert bars.status_code not in (401, 403)
    for method, template in api_routes(app):
        if (method, template) in login_guard.PUBLIC_ROUTES or template == "/api/market/bars":
            continue
        resp = client.request(method, fill(template), headers={**head, **ORIGIN})
        assert resp.status_code == 403, (method, template)
    assert client.get("/api/market/bars", headers={auth.REFRESHER_HEADER: "x" * 43}
                      ).status_code == 401
    assert ws_close_code(client, "/ws", **head, **ORIGIN) == 4403


def test_the_monitor_token_is_accepted_only_on_its_exact_list(app, client, password):
    token = _token(auth.MONITOR_TOKEN_FILE)
    head = {auth.MONITOR_HEADER: token}
    allowed = []
    for method, template in api_routes(app):
        if (method, template) in login_guard.PUBLIC_ROUTES:
            continue
        for key in ("xsp_iron_fly", "qqq_credit_spread", "spy_put_spread"):
            if "{key}" not in template and key != "xsp_iron_fly":
                continue
            auth._monitor_hits.clear()
            resp = client.request(method, fill(template, key=key), headers={**head, **ORIGIN})
            listed = (method == "GET" and template in auth.MONITOR_ROUTES
                      and ("{key}" not in template or key in auth.MONITOR_KEYS))
            if listed:
                assert resp.status_code not in (401, 403), (template, key, resp.status_code)
                allowed.append(template)
            else:
                assert resp.status_code == 403, (method, template, key, resp.status_code)
    assert set(allowed) == auth.MONITOR_ROUTES          # every listed route exists
    for excluded in ("/api/strategies/xsp_iron_fly/backtest",
                     "/api/strategies/xsp_iron_fly/backtest/stream", "/api/market/overview",
                     "/api/strategies/directory"):
        assert client.get(excluded, headers=head).status_code == 403
    assert client.post("/api/kill", headers={**head, **ORIGIN}).status_code == 403
    assert client.get("/api/positions", headers={auth.MONITOR_HEADER: "y" * 43}
                      ).status_code == 401
    assert ws_close_code(client, "/ws", **head, **ORIGIN) == 4403


def test_the_monitor_token_is_rate_limited(monkeypatch, client, password):
    head = {auth.MONITOR_HEADER: _token(auth.MONITOR_TOKEN_FILE)}
    monkeypatch.setattr(auth, "MONITOR_RATE", 3)
    codes = [client.get("/api/system/status", headers=head).status_code for _ in range(4)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429


def _db_counts() -> dict[str, int]:
    db = os.environ["DATABASE_URL"].split("///", 1)[1]
    with sqlite3.connect(db) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


def _files(root: Path) -> dict[str, float]:
    if not root.is_dir():
        return {}
    return {str(p): p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}


def test_every_monitor_route_is_read_only(monkeypatch, client, password):
    """No DB write, no file write in the history cache, no worker, no background task
    left running and no cache fill, for every listed route and both strategy keys.
    (``/api/market/overview`` is off the list: it schedules the weekly candle refresh.)"""
    from app.config import get_settings
    from app.engine.manager import engine_manager
    from app.services import fund_allocation, market

    created = []
    real_create_task = asyncio.create_task
    real_loop_create_task = asyncio.BaseEventLoop.create_task

    app_dir = str(Path(auth.__file__).resolve().parents[1])

    def note(coro, task):    # only the app's own tasks (not the test harness)
        code = getattr(coro, "cr_code", None)
        if code is not None and code.co_filename.startswith(app_dir):
            created.append((code.co_qualname, task))
        return task

    def spy(coro, *args, **kwargs):
        return note(coro, real_create_task(coro, *args, **kwargs))

    def loop_spy(self, coro, *args, **kwargs):
        return note(coro, real_loop_create_task(self, coro, *args, **kwargs))
    head = {auth.MONITOR_HEADER: _token(auth.MONITOR_TOKEN_FILE)}
    cache = Path(get_settings().history_cache_dir)
    query = {"/api/market/quotes": "?symbols=SPY"}
    for template in sorted(auth.MONITOR_ROUTES):
        for key in sorted(auth.MONITOR_KEYS):
            path = fill(template, key=key) + query.get(template, "")
            before = (_db_counts(), _files(cache), dict(engine_manager._tasks),
                      dict(market._weekly_cache), market._weekly_task,
                      fund_allocation._equity_cache)
            created.clear()
            auth._monitor_hits.clear()
            monkeypatch.setattr(asyncio, "create_task", spy)
            monkeypatch.setattr(asyncio.BaseEventLoop, "create_task", loop_spy)
            resp = client.get(path, headers=head)
            monkeypatch.setattr(asyncio, "create_task", real_create_task)
            monkeypatch.setattr(asyncio.BaseEventLoop, "create_task", real_loop_create_task)
            after = (_db_counts(), _files(cache), dict(engine_manager._tasks),
                     dict(market._weekly_cache), market._weekly_task,
                     fund_allocation._equity_cache)
            assert resp.status_code not in (401, 403), path
            assert after == before, path
            # a fetch gathered inside the request is fine; nothing may outlive the reply
            left = [name for name, task in created if not task.done()]
            assert not left, (path, left)
            if "{key}" not in template:
                break


def test_secrets_never_reach_logs_or_responses(caplog, client, password):
    caplog.set_level(logging.DEBUG)
    monitor = _token(auth.MONITOR_TOKEN_FILE)
    refresher = _token(auth.REFRESHER_TOKEN_FILE)
    bodies = [login(client, "wrong password!!").text]
    auth.reset_state()
    resp = login(client)
    sid = client.cookies.get(auth.COOKIE)
    bodies += [resp.text, client.get("/api/session").text,
               client.get("/api/system/status").text,
               client.get("/api/system/status", headers={auth.MONITOR_HEADER: monitor}).text,
               client.get("/health").text]
    stored = json.loads((auth.secrets_dir() / auth.PASSWORD_FILE).read_text())
    # (the epoch is no secret: it only ties a session to a password, and sits in the DB)
    secrets = [PASSWORD, "wrong password!!", sid, monitor, refresher, stored["hash"],
               stored["salt"]]
    for secret in secrets:
        assert secret not in caplog.text
        for body in bodies:
            assert secret not in body


# --------------------------------------------------------------------------- no route

def test_no_route_sets_the_mode_or_the_password(app):
    session_routes = {(m, t) for m, t in api_routes(app) if t.startswith("/api/session")}
    assert session_routes == {("GET", "/api/session"), ("POST", "/api/session/login"),
                              ("POST", "/api/session/logout")}
    app_dir = Path(auth.__file__).resolve().parents[1]
    for path in app_dir.rglob("*.py"):
        if path.name == "session.py" and path.parent.name == "auth":
            continue
        text = path.read_text()
        for needle in ("set_password(", "clear_password(", "PASSWORD_FILE", "install_token("):
            assert needle not in text, (path, needle)
    from app import settings_file
    for key in ("TS_SECRETS_DIR", "ALPACA_ACCOUNT_MODE", "APCA_LIVE_API_KEY_ID"):
        with pytest.raises(ValueError):
            settings_file._check({key: "x"})


# --------------------------------------------------------------------------- the CLIs

def test_set_password_cli_asks_twice_with_no_echo(monkeypatch, capsys):
    from scripts import set_password as cli
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    assert cli.main([]) == 0
    assert auth.password_is_set()
    out = capsys.readouterr()
    assert PASSWORD not in out.out + out.err


def test_set_password_cli_refuses_a_pipe_and_a_mismatch(monkeypatch):
    from scripts import set_password as cli
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit):
        cli.main([])
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    answers = iter([PASSWORD, PASSWORD + "x"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    with pytest.raises(SystemExit):
        cli.main([])
    assert auth.password_state() == "unset"


def test_set_password_cli_has_no_password_argument():
    from scripts import set_password as cli
    with pytest.raises(SystemExit):
        cli.main(["--password", "x"])


def test_monitor_get_allows_only_the_list_and_only_this_mac(monkeypatch, capsys):
    from scripts import monitor_get as cli
    assert cli.allowed("/api/system/status")
    assert cli.allowed("/api/strategies/qqq_credit_spread/pnl")
    assert cli.allowed("/api/journal/day/2026-12-21")
    assert cli.allowed("/api/account/activities?days=7")
    for path in ("/api/kill", "/api/strategies/xsp_iron_fly/backtest",
                 "/api/strategies/other/pnl", "http://evil.example/api/system/status",
                 "//evil.example/api/system/status", "/api/system/status/../../kill"):
        assert not cli.allowed(path), path
        assert cli.main([path]) == 2
    monkeypatch.setenv("TS_APP_URL", "http://192.168.1.5:8765")
    assert cli.main(["/api/system/status"]) == 2
    monkeypatch.setenv("TS_APP_URL", "http://127.0.0.1:8765")
    assert cli.main(["/api/system/status"]) == 1                 # no token file yet
    assert "install_monitor_token" in capsys.readouterr().err


def test_install_monitor_token_writes_a_private_file_and_never_prints_it(capsys):
    from scripts import install_monitor_token as cli
    assert cli.main([]) == 0
    path = auth.secrets_dir() / auth.MONITOR_TOKEN_FILE
    token = path.read_text().strip()
    assert oct(path.stat().st_mode & 0o777) == "0o600" and len(token) >= 32
    assert cli.main([]) == 0 and path.read_text().strip() == token      # kept
    assert cli.main(["--rotate"]) == 0 and path.read_text().strip() != token
    assert token not in capsys.readouterr().out


def test_the_refresher_sends_its_token_as_a_header():
    from scripts import refresh_xsp_backtest as refresher
    assert refresher.app_headers() == {}
    token = _token(auth.REFRESHER_TOKEN_FILE)
    assert refresher.app_headers() == {"X-Refresher-Token": token}


def test_the_refresh_installer_creates_the_refresher_token(tmp_path):
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "install_backtest_refresh.py"
    spec = importlib.util.spec_from_file_location("install_backtest_refresh", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    library = tmp_path / "Library"
    assert mod.ensure_refresher_token(library) is True
    token_path = library / mod.TOKEN_FILE
    token = token_path.read_text().strip()
    assert oct(token_path.stat().st_mode & 0o777) == "0o600" and len(token) >= 32
    assert mod.ensure_refresher_token(library) is False
    assert mod.ensure_refresher_token(library, rotate=True) is True
    assert token_path.read_text().strip() != token
