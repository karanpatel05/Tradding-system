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
from fastapi import FastAPI, WebSocket
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route
from starlette.websockets import WebSocketDisconnect

from app.auth import login_guard
from app.auth import session as auth
from tests._subprocess import run_python

DEFAULT_SCRYPT_N = auth._SCRYPT_N        # read at import, before the _fast_scrypt fixture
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
    assert client.get("/health").json() == {        # a test process can't trade (ADR-0029)
        "status": "ok", "trader": False, "settings_writable": False}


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

        requested = []

        async def receive():
            # Like a real idle connection: the request once, then wait. (Newer Starlette's
            # FileResponse reads receive() for a disconnect while it sends: answering at
            # once forever made it spin without yielding, the CI hang on #179.)
            if not requested:
                requested.append(1)
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()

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


def test_the_running_app_takes_a_password_set_by_the_users_script_without_a_restart(client, password):
    """The script is a process of its own: nothing tells the running app about it."""
    login(client)
    assert client.get("/api/system/status").status_code == 200
    code = ("import getpass, sys\nfrom scripts import set_password\nsys.stdin.isatty = lambda: True\n"
            "getpass.getpass = lambda prompt='': 'a brand new password'\nsys.exit(set_password.main([]))\n")
    assert os.environ["TS_SECRETS_DIR"]                         # conftest's scratch folder, inherited
    out = run_python(code)
    assert out.returncode == 0, out.stderr
    assert client.get("/api/system/status").status_code == 401  # the old login ended
    assert login(client).status_code == 401                     # the old password too
    auth._failures.clear()                                      # skip the backoff delay
    assert login(client, "a brand new password").status_code == 204
    assert client.get("/api/system/status").status_code == 200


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


def test_the_monitor_reads_range_edges_days_and_writes_nothing(client, password):
    head = {auth.MONITOR_HEADER: _token(auth.MONITOR_TOKEN_FILE), **ORIGIN}
    base = "/api/strategies/qqq_range_edge"
    assert client.get(f"{base}/sessions", headers=head).status_code == 200
    for method, path in (("POST", f"{base}/sessions"), ("PUT", f"{base}/cap"), ("POST", f"{base}/activate"),
                         ("POST", f"{base}/stop"), ("PUT", f"{base}/allocation"), ("GET", f"{base}/backtest")):
        assert client.request(method, path, headers=head, json={}).status_code in (403, 405), path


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
    (``/api/market/overview`` is off the list: it schedules the weekly candle refresh.)
    The ledger's order-history cache is deliberately exempt (an exact broker mirror that
    bounds reads; see ledger._cached_history), so it isn't measured here."""
    from app.config import get_settings
    from app.engine.manager import engine_manager
    from app.broker import account_mode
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
                      fund_allocation._equity_cache, account_mode.db_caps())
            created.clear()
            auth._monitor_hits.clear()
            monkeypatch.setattr(asyncio, "create_task", spy)
            monkeypatch.setattr(asyncio.BaseEventLoop, "create_task", loop_spy)
            resp = client.get(path, headers=head)
            monkeypatch.setattr(asyncio, "create_task", real_create_task)
            monkeypatch.setattr(asyncio.BaseEventLoop, "create_task", real_loop_create_task)
            after = (_db_counts(), _files(cache), dict(engine_manager._tasks),
                     dict(market._weekly_cache), market._weekly_task,
                     fund_allocation._equity_cache, account_mode.db_caps())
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


# --------------------------------------------------------------------------- review #1

def test_a_neighbour_apps_odd_cookie_never_hides_the_session(client, password):
    """Cookies ignore ports: PaperNest or a dev server on this host can set cookies that
    the stdlib parser chokes on. The guard must still see ts_session (Kill included)."""
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    for neighbour in ('pn={"x":1,"y":2}', "theme=dark mode", 'q="unterminated', "b=a\\b"):
        cookie = f"{neighbour}; {auth.COOKIE}={sid}"
        bare = TestClient(client.app, raise_server_exceptions=False)
        assert bare.get("/api/system/status", headers={"Cookie": cookie}).status_code == 200
        assert bare.post("/api/kill", headers={**ORIGIN, "Cookie": cookie}).status_code \
            not in (401, 403)
        assert ws_close_code(bare, "/ws", Cookie=cookie, **ORIGIN) != 4401


def test_a_locked_session_table_never_blocks_a_logged_in_request(monkeypatch, client,
                                                                 password):
    """The touch is best effort, and a failed read falls back to this session's last
    check: a long write lock never turns Kill into a 500."""
    login(client)
    assert client.get("/api/system/status").status_code == 200       # cached now

    async def locked(*args, **kwargs):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_read_session", locked)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)                  # force a re-read
    assert client.get("/api/system/status").status_code == 200
    auth._session_cache.clear()                                       # nothing cached:
    resp = client.get("/api/system/status")
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"  # retry, not 401


def test_a_failed_touch_still_admits_the_request(monkeypatch, client, password):
    login(client)
    auth._session_cache.clear()
    monkeypatch.setattr(auth, "_TOUCH_SECONDS", -1.0)                # every check touches

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("database is locked")
    from app.db import base
    real = base.SessionLocal
    calls = {"n": 0}

    def session_local(*a, **k):
        calls["n"] += 1
        if calls["n"] > 1:            # the read works, the touch's write fails
            raise RuntimeError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(base, "SessionLocal", session_local)
    assert client.get("/api/system/status").status_code == 200


# --------------------------------------------------------------------------- review #3

def test_a_scrypt_cost_hashlib_would_refuse_is_an_unusable_file(password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    stored = json.loads(path.read_text())
    for n, r in ((2 ** 16, 8), (2 ** 15, 16)):
        path.write_text(json.dumps({**stored, "n": n, "r": r}))
        os.chmod(path, 0o600)
        assert auth.password_state() == "invalid", (n, r)
        assert auth.password_is_set() is False
    # the real default cost fits, and hashlib agrees at the limit
    assert auth._scrypt_memory(2 ** 15, 8, 1) <= auth._SCRYPT_MAXMEM
    import hashlib
    hashlib.scrypt(b"x", salt=b"s" * 16, n=2 ** 15, r=8, p=1, maxmem=auth._SCRYPT_MAXMEM)


def test_set_password_refuses_a_cost_over_the_memory_limit(monkeypatch):
    monkeypatch.setattr(auth, "_SCRYPT_N", 2 ** 16)
    with pytest.raises(ValueError):
        auth.set_password(PASSWORD)
    assert auth.password_state() == "unset"


# --------------------------------------------------------------------------- review #4

def _ws_app():
    small = FastAPI()

    @small.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        while True:
            await websocket.send_text("tick")
            await asyncio.sleep(0.01)

    small.add_middleware(login_guard.AppLoginMiddleware)
    return small


def test_an_open_websocket_closes_when_its_login_ends(monkeypatch, client, password):
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 0.05)
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    for end in ("logout", "password change"):
        auth.reset_state()
        if end == "password change":
            auth.set_password(PASSWORD)
            login(client)
            sid = client.cookies.get(auth.COOKIE)
        small = TestClient(_ws_app())
        with small.websocket_connect("/ws", headers={"Cookie": f"{auth.COOKIE}={sid}",
                                                     **ORIGIN}) as ws:
            assert ws.receive_text() == "tick"
            if end == "logout":
                asyncio.run(auth.delete_session(sid))
            else:
                auth.set_password("a brand new password")
            code = None
            for _ in range(500):
                message = ws.receive()
                if message["type"] == "websocket.close":
                    code = message["code"]
                    break
            assert code == 4401, end


def test_an_open_websocket_stays_open_while_its_login_is_valid(monkeypatch, client,
                                                                password):
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 0.02)
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    small = TestClient(_ws_app())
    with small.websocket_connect("/ws", headers={"Cookie": f"{auth.COOKIE}={sid}",
                                                 **ORIGIN}) as ws:
        for _ in range(30):                        # several re-checks pass
            assert ws.receive_text() == "tick"


# --------------------------------------------------------------------------- review #5

def test_two_x_forwarded_for_headers_use_the_proxys_entry():
    scope = {"client": ("127.0.0.1", 1), "headers": [
        (b"x-forwarded-for", b"100.64.0.7"),                       # the client's own
        (b"x-forwarded-for", b"100.64.0.8, 192.168.1.66")]}          # the proxy appended
    assert auth.client_key(scope) == "192.168.1.66"


def test_run_web_trusts_forwarded_headers_only_from_loopback():
    text = (Path(__file__).resolve().parents[2] / "scripts" / "run_web.sh").read_text()
    assert '--forwarded-allow-ips "127.0.0.1,::1"' in text


# --------------------------------------------------------------------------- review #6

def test_logout_deletes_the_server_side_session(client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    assert client.post("/api/session/logout", headers=ORIGIN).status_code == 204
    bare = TestClient(client.app, raise_server_exceptions=False)
    assert bare.get("/api/system/status",
                    headers={"Cookie": f"{auth.COOKIE}={sid}"}).status_code == 401


def test_the_websocket_origin_check_includes_the_port(client, password):
    login(client)
    assert ws_close_code(client, "/ws", Origin="http://testserver:3000") == 4403
    assert ws_close_code(client, "/ws", Origin="https://testserver") == 4403   # scheme


def test_login_and_logout_need_our_origin(client, password):
    assert client.post("/api/session/login", json={"password": PASSWORD}).status_code == 403
    assert login(client).status_code == 204
    assert client.post("/api/session/logout").status_code == 403
    assert client.post("/api/session/logout",
                       headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.get("/api/system/status").status_code == 200        # still logged in


def test_parallel_guesses_from_one_key_get_429(client, password):
    key = "testclient"
    auth.begin_attempt(key)                                            # one in flight
    assert auth.retry_after(key) == 1.0
    assert login(client, "wrong password!!").status_code == 429
    auth.end_attempt(key, ok=False)


def test_an_observer_still_accepts_login_and_logout(monkeypatch, client, password):
    from app.engine import trader_lock
    monkeypatch.setattr(trader_lock, "is_observer", lambda: True)
    assert login(client).status_code == 204
    assert client.post("/api/kill", headers=ORIGIN).status_code == 503
    assert client.post("/api/session/logout", headers=ORIGIN).status_code == 204


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660])
def test_a_secrets_file_others_can_read_is_refused(mode, password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    os.chmod(path, mode)
    assert auth.password_state() == "invalid"
    auth.install_token(auth.MONITOR_TOKEN_FILE)
    token_path = auth.secrets_dir() / auth.MONITOR_TOKEN_FILE
    token = token_path.read_text().strip()
    os.chmod(token_path, mode)
    assert auth.token_matches(auth.MONITOR_TOKEN_FILE, token) is False


def test_a_secrets_file_owned_by_someone_else_is_refused(monkeypatch, password):
    me = os.getuid()
    monkeypatch.setattr(auth.os, "getuid", lambda: me + 1)
    assert auth.password_state() == "invalid"


def test_a_short_token_is_refused():
    path = auth.secrets_dir() / auth.MONITOR_TOKEN_FILE
    auth.write_private(path, b"x" * 31 + b"\n")
    assert auth.token_matches(auth.MONITOR_TOKEN_FILE, "x" * 31) is False
    auth.write_private(path, b"y" * 32 + b"\n")
    assert auth.token_matches(auth.MONITOR_TOKEN_FILE, "y" * 32) is True


def test_every_password_gets_its_own_salt():
    auth.set_password(PASSWORD)
    first = json.loads((auth.secrets_dir() / auth.PASSWORD_FILE).read_text())
    auth.set_password(PASSWORD)
    second = json.loads((auth.secrets_dir() / auth.PASSWORD_FILE).read_text())
    assert first["salt"] != second["salt"] and first["hash"] != second["hash"]
    assert len(base64_decode(first["salt"])) == 16


def base64_decode(text):
    import base64
    return base64.b64decode(text)


def test_the_default_scrypt_cost(monkeypatch):
    assert DEFAULT_SCRYPT_N == 2 ** 15                                # the shipped cost
    monkeypatch.setattr(auth, "_SCRYPT_N", DEFAULT_SCRYPT_N)          # undo _fast_scrypt
    auth.set_password(PASSWORD)
    stored = json.loads((auth.secrets_dir() / auth.PASSWORD_FILE).read_text())
    assert (stored["n"], stored["r"], stored["p"]) == (2 ** 15, 8, 1)


def test_comparisons_are_constant_time(monkeypatch, password):
    calls = []
    real = auth.hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)
    monkeypatch.setattr(auth.hmac, "compare_digest", spy)
    auth.install_token(auth.MONITOR_TOKEN_FILE)
    auth.token_matches(auth.MONITOR_TOKEN_FILE, "z" * 43)
    asyncio.run(auth.verify_password("wrong password!!"))
    assert len(calls) == 2


def test_session_ids_are_long_and_random(password):
    epoch = auth.current_epoch()
    ids = {asyncio.run(auth.create_session(epoch))[0] for _ in range(5)}
    assert len(ids) == 5 and all(len(i) >= 43 for i in ids)


# --------------------------------------------------------------------------- review #7

def test_an_over_long_password_is_never_echoed(client, password):
    long = "p" * 5000
    for body in ({"password": long}, {"password": 12345}, {"pw": long}, ["x"]):
        resp = client.post("/api/session/login", json=body, headers=ORIGIN)
        assert resp.status_code == 422
        assert long not in resp.text and "12345" not in resp.text
        assert "input" not in resp.json()


# --------------------------------------------------------------------------- nits

def test_head_health_works(client, password):
    assert client.head("/health").status_code == 200


def test_only_a_real_cors_preflight_passes_the_guard(client, password):
    assert client.options("/api/system/status").status_code == 401
    pre = client.options("/api/system/status", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"})
    assert pre.status_code == 200


def test_a_nul_in_the_spa_path_is_not_a_500(tmp_path):
    from app.static import mount_frontend
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("index")
    small = FastAPI()
    mount_frontend(small, str(dist))
    assert TestClient(small).get("/a%00b").text == "index"


def test_monitor_get_refuses_a_trailing_newline():
    from scripts import monitor_get as cli
    assert not cli.allowed("/api/system/status\n")



# --------------------------------------------------------------------------- review round 2

def _lock_reads(monkeypatch):
    async def locked(*args, **kwargs):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_read_session", locked)


def test_the_busy_fallback_is_bounded(monkeypatch, client, password):
    login(client)
    assert client.get("/api/system/status").status_code == 200        # a good read
    _lock_reads(monkeypatch)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
    assert client.get("/api/system/status").status_code == 200        # within the grace
    real = time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + auth._FALLBACK_SECONDS + 1)
    resp = client.get("/api/system/status")
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"


def test_the_busy_fallback_still_checks_the_epoch(monkeypatch, client, password):
    login(client)
    assert client.get("/api/system/status").status_code == 200
    _lock_reads(monkeypatch)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
    monkeypatch.setattr(auth, "current_epoch", lambda: "f" * 32)   # a new password
    assert client.get("/api/system/status").status_code == 401


def test_the_busy_fallback_still_checks_the_expiry(monkeypatch, client, password):
    login(client)
    assert client.get("/api/system/status").status_code == 200
    key = next(iter(auth._session_cache))
    epoch, created, seen, read = auth._session_cache[key]
    auth._session_cache[key] = (epoch, created, seen - auth.IDLE_SECONDS - 1, read)
    _lock_reads(monkeypatch)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
    assert client.get("/api/system/status").status_code == 401


def test_a_busy_db_is_not_retried_on_every_request(monkeypatch, client, password):
    login(client)
    assert client.get("/api/system/status").status_code == 200
    calls = []

    async def locked(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_read_session", locked)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
    for _ in range(5):
        assert client.get("/api/system/status").status_code == 200
    assert len(calls) == 1                              # then the busy window answers


def test_the_session_route_is_503_when_busy(monkeypatch, client, password):
    login(client)
    auth._session_cache.clear()
    _lock_reads(monkeypatch)
    resp = client.get("/api/session")
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"


def test_a_websocket_upgrade_is_1013_when_busy_and_4401_without_a_session(
        monkeypatch, client, password):
    login(client)
    assert ws_close_code(TestClient(client.app), "/ws", **ORIGIN) == 4401
    auth._session_cache.clear()
    _lock_reads(monkeypatch)
    assert ws_close_code(client, "/ws", **ORIGIN) == 1013


def _ticks(ws, n):
    for _ in range(n):
        message = ws.receive()
        if message["type"] == "websocket.close":
            return message["code"]
    return None


def test_a_busy_recheck_within_the_grace_keeps_the_websocket_open(monkeypatch, client,
                                                                   password):
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 0.02)
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    small = TestClient(_ws_app())
    with small.websocket_connect("/ws", headers={"Cookie": f"{auth.COOKIE}={sid}",
                                                 **ORIGIN}) as ws:
        assert ws.receive_text() == "tick"
        _lock_reads(monkeypatch)
        monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
        assert _ticks(ws, 40) is None                    # several busy re-checks pass


def test_a_websocket_closes_once_the_db_stays_unreadable(monkeypatch, client, password):
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 0.02)
    monkeypatch.setattr(auth, "_FALLBACK_SECONDS", 0.1)
    monkeypatch.setattr(auth, "_BUSY_RETRY_SECONDS", 0.0)
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    small = TestClient(_ws_app())
    with small.websocket_connect("/ws", headers={"Cookie": f"{auth.COOKIE}={sid}",
                                                 **ORIGIN}) as ws:
        assert ws.receive_text() == "tick"
        _lock_reads(monkeypatch)
        monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
        assert _ticks(ws, 2000) == 1013


def test_a_websocket_closes_at_its_expiry_whatever_the_db_says(monkeypatch, client,
                                                               password):
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 30.0)    # no re-check due
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    real = auth.validate_session

    async def short(session_id):
        info = await real(session_id)
        return info and auth.SessionInfo(expires_at=time.time() + 0.1)
    monkeypatch.setattr(auth, "validate_session", short)
    small = TestClient(_ws_app())
    with small.websocket_connect("/ws", headers={"Cookie": f"{auth.COOKIE}={sid}",
                                                 **ORIGIN}) as ws:
        assert _ticks(ws, 2000) == 4401


def test_the_websocket_recheck_interval_is_30s():
    assert login_guard.WS_RECHECK_SECONDS == 30.0


def test_after_the_close_the_app_can_send_nothing(monkeypatch, client, password):
    """guarded_send refuses once closed, and the app task is cancelled."""
    monkeypatch.setattr(login_guard, "WS_RECHECK_SECONDS", 0.02)
    sent = {"n": 0, "after": 0, "closed": False}
    small = FastAPI()

    @small.websocket("/ws")
    async def ws_route(websocket: WebSocket):
        await websocket.accept()
        while True:
            try:
                await websocket.send_text("tick")
            except RuntimeError:
                sent["after"] += 1
                raise
            sent["n"] += 1
            await asyncio.sleep(0.01)

    small.add_middleware(login_guard.AppLoginMiddleware)
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    with TestClient(small).websocket_connect(
            "/ws", headers={"Cookie": f"{auth.COOKIE}={sid}", **ORIGIN}) as ws:
        assert ws.receive_text() == "tick"
        asyncio.run(auth.delete_session(sid))
        assert _ticks(ws, 2000) == 4401
        count = sent["n"]
        time.sleep(0.1)
        assert sent["n"] == count                         # nothing sent after the close


def test_logout_during_a_lock_keeps_the_cookie_so_the_retry_finishes_it(monkeypatch,
                                                                         client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    from app.db import base
    real = base.SessionLocal

    def locked(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(base, "SessionLocal", locked)
    resp = client.post("/api/session/logout", headers=ORIGIN)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"
    assert "set-cookie" not in resp.headers                  # the browser keeps it
    bare = TestClient(client.app, raise_server_exceptions=False)
    cookie = {"Cookie": f"{auth.COOKIE}={sid}"}
    assert bare.get("/api/system/status", headers=cookie).status_code == 401  # refused here
    monkeypatch.setattr(base, "SessionLocal", real)          # the lock clears
    retry = client.post("/api/session/logout", headers=ORIGIN)
    assert retry.status_code == 204 and "Max-Age=0" in retry.headers["set-cookie"]
    db = os.environ["DATABASE_URL"].split("///", 1)[1]
    with sqlite3.connect(db) as conn:
        assert not conn.execute("SELECT 1 FROM app_sessions WHERE id_hash = ?",
                                (auth._hash_id(sid),)).fetchone()     # the row is gone
    auth.reset_state()                                        # e.g. another process
    assert bare.get("/api/system/status", headers=cookie).status_code == 401


def test_anonymous_logouts_never_grow_the_revoked_list(monkeypatch, client, password):
    from app.db import base

    def locked(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(base, "SessionLocal", locked)
    anon = TestClient(client.app, raise_server_exceptions=False)
    for i in range(50):
        anon.post("/api/session/logout",
                  headers={**ORIGIN, "Cookie": f"{auth.COOKIE}=random-{i}"})
    assert auth._revoked == {}


def test_old_revoked_entries_are_pruned(monkeypatch, client, password):
    auth._revoked["old"] = time.time() - auth.ABSOLUTE_SECONDS - 10
    login(client)
    from app.db import base

    def locked(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(base, "SessionLocal", locked)
    client.post("/api/session/logout", headers=ORIGIN)
    assert "old" not in auth._revoked and len(auth._revoked) == 1


def test_login_during_a_lock_is_503(monkeypatch, client, password):
    async def locked(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "create_session", locked)
    resp = login(client)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "1"


def test_x_forwarded_proto_counts_only_from_the_local_proxy(app, password):
    lan = TestClient(app, client=("192.168.1.66", 1), raise_server_exceptions=False)
    head = {"X-Forwarded-Proto": "https", "Origin": "https://testserver"}
    assert lan.post("/api/session/login", json={"password": PASSWORD},
                    headers=head).status_code == 403          # XFP ignored: http here
    local = TestClient(app, client=("127.0.0.1", 1), raise_server_exceptions=False)
    resp = local.post("/api/session/login", json={"password": PASSWORD}, headers=head)
    assert resp.status_code == 204 and "Secure" in resp.headers["set-cookie"]


def test_parse_refuses_n_too_large_for_r(password):
    path = auth.secrets_dir() / auth.PASSWORD_FILE
    stored = json.loads(path.read_text())
    path.write_text(json.dumps({**stored, "n": 2 ** 16, "r": 1}))
    os.chmod(path, 0o600)
    assert auth.password_state() == "invalid"


def test_the_client_key_is_capped_even_from_uvicorn():
    assert len(auth.client_key({"client": ("x" * 300, 1), "headers": []})) == 64



# --------------------------------------------------------------------------- review round 3

def _busy_now(monkeypatch):
    """A failed read just now: the next requests are inside the 5 s busy window."""
    monkeypatch.setattr(auth, "_db_busy_until", time.time() + 60)
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)


def test_the_busy_window_never_extends_past_the_fallback_bound(monkeypatch, client,
                                                                password):
    login(client)
    key = next(iter(auth._session_cache))
    epoch, created, seen, _read = auth._session_cache[key]
    auth._session_cache[key] = (epoch, created, seen, time.time() - auth._FALLBACK_SECONDS - 1)
    _busy_now(monkeypatch)
    resp = client.get("/api/system/status")
    assert resp.status_code == 503                    # too old to admit, even in the window


def test_the_busy_window_still_refuses_revoked_and_expired(monkeypatch, client, password):
    login(client)
    key = next(iter(auth._session_cache))
    epoch, created, seen, read = auth._session_cache[key]
    _busy_now(monkeypatch)
    assert client.get("/api/system/status").status_code == 200          # fresh enough
    auth._session_cache[key] = (epoch, created, seen - auth.IDLE_SECONDS - 1, read)
    assert client.get("/api/system/status").status_code == 401          # expired
    auth._session_cache[key] = (epoch, created, seen, read)
    auth._revoked[key] = time.time()
    assert client.get("/api/system/status").status_code == 401          # revoked
    auth._revoked.clear()
    monkeypatch.setattr(auth, "current_epoch", lambda: "f" * 32)
    assert client.get("/api/system/status").status_code == 401          # new password


def test_a_login_in_the_busy_window_works_at_once(monkeypatch, client, password):
    _busy_now(monkeypatch)
    assert login(client).status_code == 204
    assert client.get("/api/system/status").status_code == 200


def test_the_cookie_is_not_secure_for_a_lan_peer_claiming_https(app, password):
    lan = TestClient(app, client=("192.168.1.66", 1), raise_server_exceptions=False)
    resp = lan.post("/api/session/login", json={"password": PASSWORD},
                    headers={"X-Forwarded-Proto": "https", **ORIGIN})
    assert resp.status_code == 204 and "Secure" not in resp.headers["set-cookie"]



# --------------------------------------------------------------------------- review round 4

def _db_path():
    return os.environ["DATABASE_URL"].split("///", 1)[1]


def _row_exists(sid):
    with sqlite3.connect(_db_path()) as conn:
        return conn.execute("SELECT 1 FROM app_sessions WHERE id_hash = ?",
                            (auth._hash_id(sid),)).fetchone() is not None


def test_a_busy_logout_is_finished_by_the_server_without_a_browser_retry(monkeypatch,
                                                                         app, password):
    """#182 reloads after logout whatever the answer: the server must finish it."""
    user = TestClient(app, raise_server_exceptions=False)
    other = TestClient(app, raise_server_exceptions=False)
    login(user)
    login(other)
    sid = user.cookies.get(auth.COOKIE)
    real = auth._delete_rows

    async def locked(keys):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_delete_rows", locked)
    assert user.post("/api/session/logout", headers=ORIGIN).status_code == 503
    assert _row_exists(sid)
    monkeypatch.setattr(auth, "_delete_rows", real)              # the lock clears
    auth._session_cache.clear()
    scheduled = []
    monkeypatch.setattr(auth, "_schedule_flush", lambda: scheduled.append(1))
    assert other.get("/api/system/status").status_code == 200    # any good read
    assert scheduled                                             # starts the retry
    assert asyncio.run(auth.flush_revoked()) is True             # (what the task runs)
    assert not _row_exists(sid) and auth._revoked == {}
    auth.reset_state()                                           # a restart
    bare = TestClient(app, raise_server_exceptions=False)
    cookie = {"Cookie": f"{auth.COOKIE}={sid}"}
    assert bare.get("/api/system/status", headers=cookie).status_code == 401
    assert bare.get("/api/session", headers=cookie).json()["authenticated"] is False


def test_the_background_retry_finishes_a_busy_logout(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    monkeypatch.setattr(auth, "_FLUSH_RETRY_SECONDS", 0.01)
    real = auth._delete_rows
    fails = {"n": 3}

    async def flaky(keys):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise RuntimeError("database is locked")
        await real(keys)

    async def run():
        monkeypatch.setattr(auth, "_delete_rows", flaky)
        with pytest.raises(RuntimeError):
            await auth.delete_session(sid)
        for _ in range(200):
            if not auth._revoked:
                break
            await asyncio.sleep(0.01)
    asyncio.run(run())
    assert auth._revoked == {} and not _row_exists(sid)


def test_a_read_racing_the_delete_cannot_recache_the_session(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    key = auth._hash_id(sid)
    real = auth._delete_rows
    seen = {}

    async def racing(keys):
        seen["during"] = await auth.validate_session(sid)       # refused during the delete
        auth._session_cache[key] = ("x", 0.0, 0.0, time.time())  # a read that re-cached it
        await real(keys)
    monkeypatch.setattr(auth, "_delete_rows", racing)
    asyncio.run(auth.delete_session(sid))
    assert seen["during"] is None
    assert key not in auth._session_cache
    assert asyncio.run(auth.validate_session(sid)) is None


def test_a_cancelled_delete_still_revokes_a_known_session(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)

    async def cancelled(keys):
        raise asyncio.CancelledError()
    monkeypatch.setattr(auth, "_delete_rows", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(auth.delete_session(sid))
    assert auth._hash_id(sid) in auth._revoked


def test_the_bound_is_measured_after_a_slow_failed_read(monkeypatch, client, password):
    login(client)
    key = next(iter(auth._session_cache))
    epoch, created, seen, _ = auth._session_cache[key]
    auth._session_cache[key] = (epoch, created, seen, time.time() - 60)   # 60 s old
    monkeypatch.setattr(auth, "_CACHE_SECONDS", 0.0)
    real = time.time
    offset = {"s": 0.0}
    monkeypatch.setattr(auth.time, "time", lambda: real() + offset["s"])

    async def slow_locked(k):
        offset["s"] = 70.0                     # the read took 70 s: now 130 s old
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_read_session", slow_locked)
    assert client.get("/api/system/status").status_code == 503



# --------------------------------------------------------------------------- review round 5

def test_a_second_logout_under_a_lock_never_unrevokes(monkeypatch, client, password):
    """#182 retries a 503 logout: the retry must not undo the first one's refusal."""
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    key = auth._hash_id(sid)

    async def locked(keys):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_delete_rows", locked)
    monkeypatch.setattr(auth, "_schedule_flush", lambda: None)
    assert client.post("/api/session/logout", headers=ORIGIN).status_code == 503
    first = auth._revoked[key]
    assert client.post("/api/session/logout", headers=ORIGIN).status_code == 503
    assert auth._revoked[key] == first                     # still refused, not re-dated
    bare = TestClient(client.app, raise_server_exceptions=False)
    assert bare.get("/api/system/status",
                    headers={"Cookie": f"{auth.COOKIE}={sid}"}).status_code == 401


def test_concurrent_logouts_of_one_session_keep_it_refused(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)

    async def locked(keys):
        await asyncio.sleep(0.01)
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_delete_rows", locked)
    monkeypatch.setattr(auth, "_schedule_flush", lambda: None)

    async def both():
        return await asyncio.gather(auth.delete_session(sid), auth.delete_session(sid),
                                    return_exceptions=True)
    asyncio.run(both())
    assert auth._hash_id(sid) in auth._revoked and auth._deleting == {}
    assert asyncio.run(auth.validate_session(sid)) is None


def test_a_pending_logout_never_delays_a_request(monkeypatch, client, password):
    """No flush inline: a stale read with logouts pending returns while the flush still runs."""
    login(client)
    auth._revoked["pending"] = time.time()
    flush = []

    async def slow(keys):
        flush.append("started")
        await asyncio.sleep(5)                   # e.g. the DB's busy timeout
        flush.append("ended")
        return 0
    monkeypatch.setattr(auth, "_delete_rows", slow)
    auth._session_cache.clear()
    assert client.get("/api/system/status").status_code == 200
    assert "ended" not in flush                  # it wasn't waited for, however slow the machine is


def test_a_read_that_straddled_the_delete_is_refused_and_dropped(client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    key = auth._hash_id(sid)
    asyncio.run(auth.delete_session(sid))
    auth._session_cache[key] = ("x", 0.0, time.time(), time.time())   # late re-cache
    assert asyncio.run(auth.validate_session(sid)) is None
    assert key not in auth._session_cache


def test_pruning_ended_entries_drops_their_cache_too():
    auth._ended["old"] = time.time() - auth._ENDED_SECONDS - 1
    auth._session_cache["old"] = ("x", 0.0, 0.0, time.time())
    auth._mark_ended(["new"])
    assert "old" not in auth._ended and "old" not in auth._session_cache
    assert list(auth._ended) == ["new"]


def test_anonymous_logouts_leave_no_trace(client, password):
    anon = TestClient(client.app, raise_server_exceptions=False)
    for i in range(20):
        assert anon.post("/api/session/logout", headers={
            **ORIGIN, "Cookie": f"{auth.COOKIE}=random-{i}"}).status_code == 204
    assert auth._ended == {} and auth._revoked == {} and auth._deleting == {}


def test_the_background_retry_pauses_between_tries(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    pauses = []

    async def pause(seconds):
        pauses.append(seconds)
        if len(pauses) >= 3:
            auth._revoked.clear()                # stop the loop
    monkeypatch.setattr(auth, "_sleep", pause)

    async def locked(keys):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(auth, "_delete_rows", locked)

    async def run():
        with pytest.raises(RuntimeError):
            await auth.delete_session(sid)
        await auth._flush_task
    asyncio.run(run())
    assert pauses and all(p == auth._FLUSH_RETRY_SECONDS == 5.0 for p in pauses)


def test_a_retry_task_stranded_in_a_closed_loop_is_replaced(monkeypatch):
    async def never():
        await asyncio.sleep(3600)

    async def strand():
        auth._flush_task = asyncio.get_running_loop().create_task(never())
    loop = asyncio.new_event_loop()
    loop.run_until_complete(strand())
    loop.close()                                   # the task never ran, never finished
    stranded = auth._flush_task
    auth._revoked["k"] = time.time()

    async def ok(keys):
        return 0

    async def run():
        monkeypatch.setattr(auth, "_delete_rows", ok)
        auth._schedule_flush()
        assert auth._flush_task is not stranded
        await auth._flush_task
    asyncio.run(run())
    assert auth._revoked == {}


def test_a_read_in_flight_across_a_logout_is_refused_itself(monkeypatch, client, password):
    login(client)
    sid = client.cookies.get(auth.COOKIE)
    key = auth._hash_id(sid)
    real_read = auth._read_session
    auth._session_cache.clear()

    async def run():
        gate = asyncio.Event()

        async def slow_read(k):
            row = await real_read(k)          # the row as it was before the delete
            await gate.wait()
            return row
        monkeypatch.setattr(auth, "_read_session", slow_read)
        poll = asyncio.create_task(auth.validate_session(sid))
        await asyncio.sleep(0.05)
        await auth.delete_session(sid)
        gate.set()
        during = await poll
        monkeypatch.setattr(auth, "_read_session", real_read)
        return during, key in auth._session_cache, await auth.validate_session(sid)
    during, cached, after = asyncio.run(run())
    assert during is None and not cached and after is None
