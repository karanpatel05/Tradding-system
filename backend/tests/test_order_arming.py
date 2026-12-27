"""ADR-0029: only an armed live service may write to Alpaca. The guard, who may arm a
process, how an unarmed one behaves, and the proof that no test can reach Alpaca.

Every key here is made up, in case a guard ever fails."""
from __future__ import annotations

import ast
import asyncio
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.broker import account_mode as am
from app.broker import alpaca_client as ac
from app.broker import orders
from app.config import get_settings
from app.engine import order_arming, trader_lock
from app.engine.manager import engine_manager
from tests import _net_guard
from tests._subprocess import run_python

BACKEND = Path(__file__).resolve().parents[1]
HOST = "paper-api.alpaca.markets"
REAL_TRANSPORT = httpx.AsyncHTTPTransport          # before conftest's offline stand-in


@pytest.fixture
def keys(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PKMADEUPMADEUPMADEUP")
    monkeypatch.setattr(s, "apca_api_secret_key", "madeupmadeupmadeup")
    monkeypatch.setattr(s, "apca_api_base_url", f"https://{HOST}")
    monkeypatch.setattr(s, "enable_live_orders", True)


@pytest.fixture
def live_service(monkeypatch):
    """The facts of a healthy live service: launched as one, the lock on, not an observer."""
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    monkeypatch.delenv(trader_lock.OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(trader_lock, "ACQUIRE_WAIT_SECONDS", 0.0)
    trader_lock.release()
    yield
    order_arming.disarm()
    trader_lock.release()


@pytest.fixture
def quiet_startup(monkeypatch):
    """The lifespan without its background readers; records what would run a strategy."""
    calls = []

    async def recovery():
        calls.append("recovery")
    monkeypatch.setattr(main, "_startup_recovery", recovery)
    from app.services import alpaca_status, calendar_check, fee_reconciler
    from app.broker import status

    async def idle(*a, **k):
        await asyncio.sleep(3600)
    from app.broker import trade_stream
    from app.services import fund_allocation
    monkeypatch.setattr(trade_stream, "run_shadow", idle)
    monkeypatch.setattr(fund_allocation, "run_snapshot_scheduler", idle)
    monkeypatch.setattr(calendar_check, "run_daily", idle)
    monkeypatch.setattr(alpaca_status, "alpaca_refresher", idle)
    monkeypatch.setattr(status, "refresher", idle)
    monkeypatch.setattr(fee_reconciler, "monitor_fees", idle)
    return calls


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def send_alert(kind, message, data=None):
        sent.append((kind, message))
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    return sent


HELD = "QQQ301115C00660000"


def _account(req):
    """Alpaca's answers to reads: one app order still working and one contract the app holds,
    so that every cancel and the flatten get as far as their own write."""
    working = {"id": "made-up", "client_order_id": "tsys-w", "symbol": "QQQ", "side": "buy",
               "status": "new", "order_class": "simple", "qty": "1", "filled_qty": "0",
               "asset_class": "us_equity", "submitted_at": "2026-12-01T15:00:00Z", "legs": None}
    entry = {**working, "id": "entry", "client_order_id": "tsys-e", "symbol": HELD,
             "status": "filled", "filled_qty": "1", "asset_class": "us_option"}
    path = req.url.path
    if path == "/v2/orders":
        return httpx.Response(200, json=[working, entry])
    if path.startswith("/v2/orders/"):
        return httpx.Response(200, json=working)
    if path == "/v2/positions":
        return httpx.Response(200, json=[{"symbol": HELD, "qty": "1", "side": "long",
                                          "asset_class": "us_option"}])
    return httpx.Response(200, json={} if path == "/v2/account" else [])


def _reads_only(monkeypatch):
    """That account, failing the test on any write."""
    real = httpx.AsyncClient

    def broker(req):
        if req.method != "GET":
            pytest.fail(f"a write went out: {req.method} {req.url}")
        return _account(req)
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(**{**kw, "transport": httpx.MockTransport(broker)}))


async def _every_order_call(before=lambda: None, after=lambda name: None):
    """(name, result) of each way the app can place or cancel an order."""
    from app.broker import account
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    leg = {"expiry": date(2030, 11, 15), "right": "P"}
    legs = [{**leg, "strike": 600.0, "action": "SELL"}, {**leg, "strike": 599.0, "action": "BUY"}]
    s, l = "QQQ301115P00600000", "QQQ301115P00599000"
    fly = {"order_class": "simple", "symbol": "XSP301115P00600000", "side": "buy",
           "type": "limit", "limit_price": "1.00", "qty": "1", "position_intent": "buy_to_close"}
    port, spread = AlpacaPort("xsp_iron_fly"), AlpacaSpreadBroker("qqq_credit_spread")
    calls = {
        "equity": orders.submit_equity_order("QQQ", "enter_long", 1),
        "bracket": orders.submit_bracket_order("QQQ", "long", 1, 600, 590, 610),
        "combo": orders.submit_combo_order("QQQ", legs, net_price=0.30, action="SELL",
                                           position_intent="open"),
        "option": orders.submit_option_order(s, "buy", 1, limit_price=1.0,
                                             position_intent="buy_to_close"),
        "stop": orders.submit_option_order(s, "buy", 1, limit_price=1.1, stop_price=1.0,
                                           order_type="stop_limit",
                                           position_intent="buy_to_close"),
        "cancel symbol": orders.cancel_symbol_orders("QQQ"),
        "cancel one": account.cancel_order("made-up"),
        "flatten": orders.flatten_all(),
        "fly submit": port.submit(fly, "fly_close", 1),
        "fly cancel": port.cancel("made-up"),
        "spread submit": spread.submit_spread(s, l, 1, 0.30, True),
        "spread cancel": spread.cancel_confirmed("made-up", wait=0.01, step=0.01),
        "raw post": ac.request("POST", "/v2/orders", json={}),
        "raw delete": ac.request("DELETE", "/v2/orders/made-up"),
    }
    out = []                    # a call built with wrong arguments would prove nothing
    for name, call in calls.items():
        before()
        try:
            out.append((name, await call))
        except Exception as exc:  # noqa: BLE001 - the outcome is what's checked
            assert not isinstance(exc, (TypeError, KeyError, AttributeError)), (name, exc)
            out.append((name, exc))
        after(name)
    return out


# --- unarmed: nothing is written ---------------------------------------------------------------
@pytest.mark.parametrize("method", ["POST", "DELETE", "PATCH", "PUT", "delete"])
@pytest.mark.asyncio
async def test_an_unarmed_process_writes_nothing_whatever_the_flag(keys, monkeypatch, method):
    monkeypatch.setattr(ac, "_client", lambda: pytest.fail("a request was made"))
    for write in (True, False):
        with pytest.raises(ac.NotArmedError, match="can't send orders: it was not started as"):
            await ac.request(method, "/v2/orders", write=write)


@pytest.mark.asyncio
async def test_no_order_call_sends_anything_from_an_unarmed_process(keys, monkeypatch):
    """With keys set, the switch on and the host right: exactly what today could trade."""
    _reads_only(monkeypatch)
    from app.engine import order_store
    monkeypatch.setattr(order_store, "record_intent",
                        lambda *a, **k: pytest.fail("an intent was recorded"))
    results = dict(await _every_order_call())
    for name in ("equity", "bracket", "combo", "option", "stop", "fly submit", "spread submit"):
        assert results[name]["transmitted"] is False, name
        assert "can't send orders" in results[name]["detail"], (name, results[name])
    assert "nothing was sent" in str(results["flatten"])
    assert results["cancel one"] is False
    assert isinstance(results["raw post"], ac.NotArmedError)
    assert not isinstance(results["fly cancel"], Exception)          # refused, not a crash
    assert not isinstance(results["spread cancel"], Exception)


# --- who may arm --------------------------------------------------------------------------------
def test_arming_checks_the_facts_itself(live_service, monkeypatch):
    monkeypatch.setattr(am, "_startup_passed", True)
    assert order_arming.arm() is None and order_arming.is_armed()
    order_arming.disarm()
    assert not order_arming.is_armed() and "shutting down" in order_arming.block_reason()


@pytest.mark.parametrize("flag", [None, "", "0", "true", "yes"])
def test_only_the_launchers_flag_arms(live_service, monkeypatch, flag):
    monkeypatch.setattr(am, "_startup_passed", True)
    if flag is None:
        monkeypatch.delenv("TS_LIVE_SERVICE")
    else:
        monkeypatch.setenv("TS_LIVE_SERVICE", flag)
    assert order_arming.arm() == order_arming.NOT_LIVE and not order_arming.is_armed()


@pytest.mark.parametrize("break_it, words", [
    (lambda m: m.setattr(trader_lock._state, "observer", True), "observer"),
    (lambda m: m.setenv(trader_lock.OPT_OUT_ENV, "off"), "switched off"),
    (lambda m: m.setattr(am, "_startup_passed", False), "startup check has not passed")])
def test_each_missing_fact_keeps_it_unarmed(live_service, monkeypatch, break_it, words):
    monkeypatch.setattr(am, "_startup_passed", True)
    break_it(monkeypatch)
    assert words in order_arming.arm()
    assert not order_arming.is_armed() and words in order_arming.block_reason()


def test_a_lock_file_that_cannot_be_taken_still_arms(live_service, monkeypatch):
    """The lock fails open: a folder permission problem must not block Kill."""
    def broken(path):
        raise PermissionError("no")
    monkeypatch.setattr(trader_lock, "_try_lock", broken)
    asyncio.run(trader_lock.acquire(get_settings().database_url))
    monkeypatch.setattr(am, "_startup_passed", True)
    assert not trader_lock.is_observer() and trader_lock.failure()
    assert order_arming.arm() is None


@pytest.mark.parametrize("why, passed", [(None, True), ("no", False)])
def test_only_startups_own_record_counts(why, passed):
    am.record_startup_result(why)
    assert am.startup_check_passed() is passed


@pytest.mark.asyncio
async def test_running_the_check_again_changes_no_record(monkeypatch):
    """The 09:15 re-check runs the same check: it can neither arm a process nor take the
    recorded pass away."""
    results = {"why": None}

    async def checks(engine):
        return results["why"]
    monkeypatch.setattr(am, "_checks", checks)
    assert await am.startup_check(None) is None and not am.startup_check_passed()
    am.record_startup_result(None)
    results["why"] = "no"
    assert await am.startup_check(None) == "no" and am.startup_check_passed()


@pytest.mark.asyncio
async def test_a_failed_morning_recheck_never_disarms(armed, monkeypatch, alerts):
    """09:15 blocks new entries only: Kill, closes and stops keep writing."""
    async def bad(*a):
        return "the account read failed"

    async def fine():
        return None

    async def no_wait(_):
        return None
    monkeypatch.setattr(am, "_checks", bad)
    monkeypatch.setattr(am, "revalidate_live_keys", fine)
    monkeypatch.setattr(am, "_entries_block", None)
    assert await am.morning_recheck(engine=object(), sleep=no_wait)
    assert am.entries_block_reason()
    assert order_arming.is_armed() and ac.trading_base().startswith("https://")


def _calls(tree, names):
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")) in names:
                yield n


def test_only_the_lifespan_arms_and_disarms():
    """Anything else could arm a script, or take Kill away from a running service."""
    found = {}
    for path in [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "scripts").rglob("*.py"),
                 *(BACKEND.parent / "scripts").rglob("*.py")]:
        text = path.read_text()
        rel = path.relative_to(BACKEND.parent).as_posix()
        n = [c.func.attr if isinstance(c.func, ast.Attribute) else c.func.id
             for c in _calls(ast.parse(text), {"arm", "disarm"})]
        if n:
            found[rel] = sorted(n)
        if rel != "backend/app/engine/order_arming.py":
            assert "_armed" not in text.replace("is_armed", "").replace("_unarmed", ""), rel
    assert found == {"backend/app/main.py": ["arm", "disarm"]}


def test_only_the_lifespan_records_the_startup_check():
    found = [p.relative_to(BACKEND).as_posix() for p in (BACKEND / "app").rglob("*.py")
             if list(_calls(ast.parse(p.read_text()), {"record_startup_result"}))]
    assert found == ["app/main.py"]


def test_strategies_and_orders_ask_only_the_one_gate():
    """``trading_base`` is where permission to write is asked; the module itself is read
    only to start work, to answer Kill and to show the state (ARCHITECT)."""
    users = {p.relative_to(BACKEND / "app").as_posix() for p in (BACKEND / "app").rglob("*.py")
             if "order_arming" in p.read_text()}
    assert users - {"engine/order_arming.py"} == {
        "main.py", "broker/account_mode.py", "broker/alpaca_client.py", "engine/manager.py",
        "routers/dashboard.py", "routers/system.py", "services/strategy_controls.py"}


# Outside alpaca_client and account_mode, who may name Alpaca's keys, address or headers, and
# why that is safe. A new name here needs a review: it must only read.
_READ_ONLY = {
    "app/config.py": "the settings fields",
    "app/settings_file.py": "refuses to save the live keys",
    "app/broker/ledger.py": "the key id, to notice another account's order history",
    "app/broker/trade_stream.py": "the order stream: connects on trading_base(), listens only",
    "app/services/alpaca_status.py": "GET /v2/account",
    "app/services/alpaca_option_costs.py": "a link to Alpaca's fee schedule",
    "app/services/xsp_full_backtest.py": "a link to Alpaca's fee schedule",
    "app/strategies/iron_fly/expiry_evidence.py": "compares the address, sends nothing",
    "scripts/build_qqq_hold_snapshot.py": "GET calendar and market data",
    "scripts/daily_backtest.py": "GET calendar and market data",
    "scripts/fetch_xsp_alpaca_history.py": "GET market data",
    "scripts/refresh_comparison_backtest.py": "GET market data",
    "scripts/refresh_xsp_backtest.py": "GET calendar",
    "scripts/xsp_full_bt_data.py": "GET market data",
}
_WRITES = {"post", "put", "patch", "delete", "request", "stream", "build_request", "urlopen",
           "Request"}


def test_alpacas_keys_and_address_are_used_only_where_listed():
    pattern = re.compile(r"alpaca\.markets|apca_api_(key_id|secret_key)|APCA_(API|LIVE)_"
                         r"|live_keys\(|(ac|alpaca_client)\.(headers|base_url|_client)\(")
    found = {}
    for path in [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "scripts").rglob("*.py")]:
        rel = path.relative_to(BACKEND).as_posix()
        if rel in ("app/broker/alpaca_client.py", "app/broker/account_mode.py"):
            continue
        code = ast.parse(path.read_text())
        for node in ast.walk(code):                       # comments and docstrings don't count
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                    and ast.get_docstring(node):
                node.body = node.body[1:] or [ast.Pass()]
        if pattern.search(ast.unparse(code)):
            found[rel] = True
    assert set(found) == set(_READ_ONLY)
    writes = [f"{rel}:{c.lineno} {ast.unparse(c.func)}" for rel in _READ_ONLY
              for c in _calls(ast.parse((BACKEND / rel).read_text()), _WRITES)
              # ac.request is guarded, a literal GET only reads, the cache is a dict of ours.
              if not (ast.unparse(c.func) in ("ac.request", "alpaca_client.request", "cache.put")
                      or c.args and ast.unparse(c.args[0]) == "'GET'")]
    assert writes == []


def test_nobody_borrows_the_clients_connection_or_credentials():
    """``ac._client()`` or a bare ``headers`` would carry a write past ``trading_base``."""
    offenders = []
    for path in [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "scripts").rglob("*.py")]:
        rel = path.relative_to(BACKEND).as_posix()
        if rel == "app/broker/alpaca_client.py":
            continue
        tree = ast.parse(path.read_text())
        offenders += [f"{rel}:{n.lineno} {a.name}" for n in ast.walk(tree)
                      if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("alpaca_client")
                      for a in n.names if a.name in ("_client", "_clients", "headers", "base_url",
                                                     "trading_base", "*")]
        offenders += [f"{rel}:{n.lineno} {ast.unparse(n)}" for n in ast.walk(tree)
                      if isinstance(n, ast.Attribute) and n.attr in ("_client", "_clients")
                      and ast.unparse(n.value) in ("ac", "alpaca_client")]
    assert offenders == []


_COMMANDS = ("['sh', '-n'", "['git', 'check-ignore'")       # these never use the network
_STARTS = re.compile(r"(subprocess\.(?!CompletedProcess|CalledProcessError|TimeoutExpired)\w+"
                     r"|os\.(system|popen|fork|forkpty|exec\w+|spawn\w+|posix_spawn\w*)"
                     r"|asyncio\.create_subprocess_\w+|\w+\.subprocess_(exec|shell)"
                     r"|multiprocessing\.\w+|pty\.\w+|ProcessPoolExecutor|pytester\.\w+)")


def _process_starts(source: str) -> list[str]:
    """Every call that starts a process, and every import that would hide one."""
    found, tree = [], ast.parse(source)
    real = {a.asname: a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
            for a in n.names if a.asname}                 # import os as _os
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            head, dot, rest = ast.unparse(n.func).partition(".")
            func = real.get(head, head) + dot + rest
            if _STARTS.fullmatch(func) and not (
                    n.args and ast.unparse(n.args[0]).startswith(_COMMANDS)):
                found.append(f"{n.lineno} {func}")
        if isinstance(n, ast.ImportFrom) and n.module in ("subprocess", "os", "multiprocessing",
                                                          "pty", "asyncio.subprocess"):
            found += [f"{n.lineno} from {n.module} import {a.name}" for a in n.names
                      if n.module != "os" or _STARTS.fullmatch(f"os.{a.name}")]
    return found


def test_tests_start_processes_only_through_the_helper():
    offenders = [f"{path.name}:{hit}" for path in sorted((BACKEND / "tests").rglob("*.py"))
                 if path.name != "_subprocess.py" for hit in _process_starts(path.read_text())]
    assert offenders == []


@pytest.mark.parametrize("line", [
    "subprocess.run([sys.executable, '-c', 'x'])", "subprocess.call(['python3', 'x.py'])",
    "subprocess.Popen('python -m pytest', shell=True)", "subprocess.getoutput('curl x')",
    "os.system('python3 x.py')", "os.execv('python', [])", "from subprocess import run",
    "import subprocess as sp; sp.run(['python3'])", "asyncio.create_subprocess_shell('x')",
    "loop.subprocess_exec(p, 'python')", "multiprocessing.Process(target=f)",
    "ProcessPoolExecutor()"])
def test_the_process_check_sees_every_way_to_start_one(line):
    assert _process_starts(line)


def test_the_process_check_allows_only_the_two_listed_commands():
    for ok in ("subprocess.run(['sh', '-n', x])", "subprocess.run(['git', 'check-ignore', x])",
               "subprocess.CompletedProcess(a, 0)", "import subprocess", "asyncio.run(go())"):
        assert _process_starts(ok) == [], ok
    assert _process_starts("subprocess.run(['git', 'fetch'])")


def test_a_child_gets_nothing_that_could_make_it_live(monkeypatch):
    from tests._subprocess import child_env
    for name in ("TS_LIVE_SERVICE", "ALPACA_ACCOUNT_MODE", "APCA_LIVE_API_KEY_ID", "TS_REPO",
                 "APCA_LIVE_API_SECRET_KEY", "HTTPS_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "x")
        assert name not in child_env(), name


# Every module that can make an HTTP or websocket request, and whether it may write.
_HTTP = {"httpx", "requests", "aiohttp", "urllib", "http", "websockets", "websocket", "alpaca"}
_CLIENTS = {
    "backend/app/broker/alpaca_client.py": "the one writer, behind trading_base()",
    "backend/app/broker/trade_stream.py": "the trade stream: listens only",
    "backend/app/services/alpaca_status.py": "GET /v2/account",
}


def test_every_alpaca_write_passes_the_guard():
    """No module may talk to Alpaca's write endpoints on its own: outside alpaca_client,
    code that names Alpaca's API may only GET with an HTTP library."""
    offenders = []
    for path in [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "scripts").rglob("*.py")]:
        rel = path.relative_to(BACKEND.parent).as_posix()
        if rel == "backend/app/broker/alpaca_client.py":
            continue
        text = path.read_text()
        tree = ast.parse(text)
        libs = {(a.name if isinstance(n, ast.Import) else n.module or "").split(".")[0]
                for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names} & _HTTP
        if not libs or "alpaca" not in text.lower():
            continue
        for c in _calls(tree, {"post", "put", "patch", "delete", "request", "stream", "send",
                               "urlopen", "Request"}):
            f = c.func
            owner = getattr(getattr(f, "value", None), "id", "")
            if owner in ("ac", "alpaca_client", "router") or rel in _CLIENTS and f.attr == "send":
                continue                      # ac.request is guarded; the stream's handshake
            offenders.append(f"{rel}:{c.lineno} {ast.unparse(f)}")
    assert offenders == []


# --- the app's startup and shutdown ----------------------------------------------------------------
def test_the_live_service_is_armed_while_it_runs_and_disarmed_before_the_lock_goes(
        live_service, quiet_startup, monkeypatch):
    seen = []
    real = {"disarm": order_arming.disarm, "release": trader_lock.release,
            "stop": engine_manager.stop_worker}
    monkeypatch.setattr(order_arming, "disarm", lambda: (seen.append("disarm"), real["disarm"]()))
    monkeypatch.setattr(trader_lock, "release",
                        lambda: (seen.append(("release", order_arming.is_armed())), real["release"]()))

    async def stop(worker_id):
        seen.append(("stop", order_arming.is_armed()))
        return await real["stop"](worker_id)
    monkeypatch.setattr(engine_manager, "stop_worker", stop)

    async def resume():
        async def work():
            await asyncio.sleep(3600)
        await engine_manager.start_worker("w", work())
    monkeypatch.setattr(main, "_resume_active_workers", resume)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is True
        assert order_arming.is_armed() and engine_manager.is_running("w")
        seen.clear()                                    # acquire() releases first
    assert seen == [("stop", True), "disarm", ("release", False)]


def test_a_backend_started_by_hand_says_it_cannot_trade_and_runs_no_strategy(
        quiet_startup, monkeypatch, alerts):
    """Otherwise it would look healthy, resume its strategies and silently not trade."""
    started = []

    async def resume():
        async def work():
            started.append(1)
        await engine_manager.start_worker("w", work())
    monkeypatch.setattr(main, "_resume_active_workers", resume)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is False
        status = client.get("/api/system/status").json()
        assert status["trader"] is False and "not started as the live service" in status["trader_reason"]
        assert not engine_manager.is_running("w") and started == []
        r = client.post("/api/strategies/qqq_credit_spread/activate")
        assert r.status_code == 409 and "can't send orders" in r.json()["detail"]
    assert alerts == []                                 # expected there, so no alarm


def _refused_start(monkeypatch, alerts):
    """How a live service that must not trade presents itself."""
    resumed = []

    async def resume():
        resumed.append(1)
    monkeypatch.setattr(main, "_resume_active_workers", resume)
    with TestClient(main.app) as client:
        health = client.get("/health").json()
        status = client.get("/api/system/status").json()
        kill = client.post("/api/kill")
        state = (trader_lock.is_observer(), trader_lock.forced(), order_arming.is_armed())
    kinds = [k for k, _ in alerts]
    return (health, status["trader"], kill.status_code, state, resumed, kinds), status, alerts[:]


def test_a_live_service_that_cannot_arm_is_treated_like_a_failed_account_check(
        live_service, quiet_startup, monkeypatch, alerts):
    """The user's fail-safe point: a loud alert, and the same handling as today when the
    startup check fails (an observer: no workers, no orders, writes refused)."""
    async def fails(engine):
        return "the live account read failed"
    with monkeypatch.context() as m:
        m.setattr(am, "startup_check", fails)
        today, _, _ = _refused_start(m, alerts)
    alerts.clear()
    with monkeypatch.context() as m:
        m.setattr(order_arming, "_problem", lambda: "a fact is missing")
        now, status, sent = _refused_start(m, alerts)
    assert now == today
    assert now[0]["trader"] is False and now[2] == 503 and now[4] == []
    assert [k for k, _ in sent] == ["account_mode_check"]
    assert "orders could not be armed: a fact is missing" in sent[0][1]
    assert "orders could not be armed" in status["trader_reason"]


def test_a_crash_while_arming_is_a_refusal(live_service, quiet_startup, monkeypatch, alerts):
    def crash():
        raise RuntimeError("x")
    monkeypatch.setattr(order_arming, "_problem", crash)
    out, _, sent = _refused_start(monkeypatch, alerts)
    assert out[0]["trader"] is False and "arming crashed (RuntimeError)" in sent[0][1]


def test_trading_without_the_lock_file_is_alerted(live_service, quiet_startup, monkeypatch, alerts):
    def broken(path):
        raise PermissionError("no")
    monkeypatch.setattr(trader_lock, "_try_lock", broken)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is True
    assert [k for k, _ in alerts] == ["trader_lock_failed"]
    from app.services import alerts as alerts_mod
    assert "trader_lock_failed" in alerts_mod._ERROR_KINDS


# --- shutdown: nothing that can write outlives the arming -----------------------------------------
@pytest.mark.parametrize("broken", [None, "kill_followup", "kill_share_close", "kill_records",
                                    "qqq", "worker"])
def test_shutdown_ends_every_sender_before_it_disarms(live_service, quiet_startup, monkeypatch,
                                                      broken):
    """Each one is running when the app stops; one that fails never keeps the process armed
    or the next one alive."""
    from app.engine import kill_followup, kill_records, kill_share_close
    from app.strategies.registry import get_strategy
    qqq = get_strategy("qqq_credit_spread")
    ended, state = [], {}

    def running(name):
        async def work():
            try:
                await asyncio.sleep(3600)
            finally:
                ended.append((name, order_arming.is_armed()))
        return work()

    async def resume():
        loop = asyncio.get_running_loop()
        await engine_manager.start_worker("w", running("worker"))
        kill_share_close._task = loop.create_task(running("share close"))
        qqq._kill_classify_task = loop.create_task(running("classification"))
        kill_followup._second = loop.create_task(running("follow-up"))
        recheck = loop.create_task(running("re-check"))
        kill_records._running.add(recheck)
        recheck.add_done_callback(kill_records._running.discard)
        await asyncio.sleep(0)
    monkeypatch.setattr(main, "_resume_active_workers", resume)
    real_wait = asyncio.wait

    async def short(tasks, timeout=None, **kw):
        return await real_wait(tasks, timeout=min(timeout or 0.2, 0.2), **kw)
    monkeypatch.setattr(kill_records.asyncio, "wait", short)

    async def boom(*a):
        raise RuntimeError("made-up")
    target = {"kill_followup": (kill_followup, "shutdown"), "kill_records": (kill_records, "shutdown"),
              "kill_share_close": (kill_share_close, "shutdown"), "qqq": (type(qqq), "shutdown"),
              "worker": (engine_manager, "stop_worker")}.get(broken)
    if target:
        monkeypatch.setattr(*target, boom)
    real_release = trader_lock.release
    monkeypatch.setattr(trader_lock, "release",
                        lambda: (state.update(armed=order_arming.is_armed()), real_release()))
    try:
        with TestClient(main.app):
            assert order_arming.is_armed()
    finally:
        kill_share_close._task = qqq._kill_classify_task = None
        kill_records._running.clear()
        engine_manager._tasks.clear()
    assert state["armed"] is False
    stopped = {name for name, armed_then in ended if armed_then}
    skipped = {None: set(), "kill_followup": {"follow-up"}, "kill_share_close": {"share close"},
               "kill_records": {"re-check"}, "qqq": {"classification"}, "worker": {"worker"}}[broken]
    assert stopped == {"worker", "share close", "classification", "follow-up", "re-check"} - skipped


@pytest.mark.asyncio
async def test_a_share_close_refused_by_the_guard_stays_pending(armed, keys, monkeypatch):
    """Disarmed between its check and its send: nothing is wrong with the close, so the next
    start sends it. "failed" would never be retried."""
    from app.engine import kill_share_close as ksc
    marks = []

    async def state():
        return {"status": "pending", "ref": None}

    async def mark(update, *, only=None):
        marks.append(update.get("status"))

    async def held(*a, **k):
        return {"QQQ": -100}

    async def account(*a, **k):
        return {"QQQ": {"qty": -100}}

    async def no(*a, **k):
        return False

    async def intent(*a, **k):
        order_arming.disarm()                       # shutdown reaches the disarm right here
        return "ref-1"
    from app.broker import ledger
    from app.engine import order_store
    for obj, name, fn in ((ksc, "_state", state), (ksc, "_mark", mark), (ksc, "_alert", no),
                          (ksc, "_alpaca_liquidating", no), (ledger, "app_net_positions", held),
                          (ledger, "account_positions", account),
                          (order_store, "record_intent", intent)):
        monkeypatch.setattr(obj, name, fn)
    monkeypatch.setattr(ksc, "can_send_now", lambda now: True)
    monkeypatch.setattr(ac, "_client", lambda: pytest.fail("a request was made"))
    assert await ksc.execute_pending() == "blocked"
    assert marks == ["sending"]                      # picked up again by rearm()


# --- a process that can't trade ---------------------------------------------------------------------
def test_an_unarmed_process_starts_nothing_that_belongs_to_the_account(quiet_startup):
    names = {name for name, _ in main._background(False)}
    assert names == {"tastytrade-status", "market-minute-archive", "calendar-horizon-check"}
    assert names < {name for name, _ in main._background(True)}
    with TestClient(main.app):
        assert "recovery" not in quiet_startup


@pytest.mark.asyncio
async def test_the_manager_itself_starts_no_worker_in_an_unarmed_process(caplog):
    async def work():
        raise AssertionError("ran")
    coro = work()
    await engine_manager.start_worker("w", coro)
    assert not engine_manager.is_running("w") and coro.cr_frame is None          # closed
    assert "Worker w NOT started: this process can't send orders" in caplog.text


def test_an_observer_gives_its_own_reason_not_the_flags(live_service, monkeypatch):
    """The real live service that lost the lock isn't "not started as the live service"."""
    monkeypatch.setattr(trader_lock._state, "observer", True)
    monkeypatch.setattr(trader_lock._state, "reason", "pid 1 holds the lock")
    assert order_arming.block_reason() == "this process can't send orders: pid 1 holds the lock"


async def _open_day(status="open"):
    from app.db import init_db
    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession
    await init_db()
    async with session_scope() as db:
        db.add(QqqSpreadSession(strategy_key="qqq_credit_spread", session_date=date(2020, 1, 2),
                                status=status, data={}))


@pytest.fixture
def open_day():
    from sqlalchemy import delete

    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession

    async def clear():
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.session_date == date(2020, 1, 2)))
    asyncio.run(_open_day())
    yield
    asyncio.run(clear())


def test_the_live_alert_names_the_days_nobody_manages(live_service, quiet_startup, monkeypatch,
                                                      alerts, open_day):
    monkeypatch.setattr(order_arming, "_problem", lambda: "a fact is missing")
    _refused_start(monkeypatch, alerts)
    assert "Not managed meanwhile: " in alerts[0][1]
    assert "qqq_credit_spread 2020-01-02 (open)" in alerts[0][1]


@pytest.mark.asyncio
async def test_an_error_day_counts_while_a_leg_of_it_is_still_open(monkeypatch):
    """"position still open after the close": its expiry still has to be booked."""
    from sqlalchemy import delete

    from app.db import init_db
    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession, TradeRecord
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    await init_db()
    days = date(2020, 1, 2), date(2020, 1, 3)
    async with session_scope() as db:
        for day, status in zip(days, ("open", "closed")):
            db.add(QqqSpreadSession(strategy_key="qqq_credit_spread", session_date=day,
                                    status="error", data={}))
            db.add(TradeRecord(strategy_key="qqq_credit_spread", symbol="QQQ200102P00200000",
                               side="sell", quantity=1.0, status=status, transmitted=True,
                               entry_time=datetime(day.year, 1, day.day, 16, tzinfo=timezone.utc)))
    try:
        text = await am.unfinished_text()
    finally:
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession).where(QqqSpreadSession.session_date.in_(days)))
            await db.execute(delete(TradeRecord).where(TradeRecord.symbol == "QQQ200102P00200000"))
    assert "2020-01-02 (error)" in text and "2020-01-03" not in text


def test_the_lock_alarm_is_only_for_a_process_that_trades(quiet_startup, monkeypatch, alerts):
    monkeypatch.setattr(trader_lock, "failure", lambda: "made-up")
    with TestClient(main.app):
        pass
    assert alerts == []


def test_the_live_alert_goes_out_even_if_the_days_cannot_be_read(live_service, quiet_startup,
                                                                monkeypatch, alerts):
    async def boom():
        raise RuntimeError("no such table")
    monkeypatch.setattr(am, "_unfinished_days", boom)
    monkeypatch.setattr(order_arming, "_problem", lambda: "a fact is missing")
    _refused_start(monkeypatch, alerts)
    assert "could not be read: check Alpaca" in alerts[0][1]


@pytest.mark.asyncio
async def test_only_the_live_service_lists_unfinished_days(monkeypatch, open_day):
    assert await am.unfinished_text() == ""            # a backend started by hand can't know


@pytest.mark.asyncio
async def test_pausing_an_open_session_here_says_nobody_manages_it(monkeypatch, open_day):
    from app.services import strategy_controls
    from app.strategies.registry import get_strategy, seed_strategy_state
    await seed_strategy_state()
    out = await strategy_controls.pause(get_strategy("qqq_credit_spread"))
    assert out["status"] == "exiting" and "NOT managed here" in out["note"]
    assert not engine_manager.is_running("qqq_credit_spread")


# --- Kill -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("with_keys", [True, False])
def test_kill_in_an_unarmed_process_says_nothing_was_sent_and_hides_nothing(
        quiet_startup, monkeypatch, with_keys, request):
    from sqlalchemy import delete, select

    from app.db.base import session_scope
    from app.db.models import TradeRecord
    if with_keys:
        request.getfixturevalue("keys")
        _reads_only(monkeypatch)

    async def records(add=False, clear=False):
        async with session_scope() as db:
            if add:
                for sent in (True, False):
                    db.add(TradeRecord(strategy_key="guard-test", symbol="QQQ301115P00600000",
                                       side="sell", quantity=1.0, status="open", transmitted=sent))
            rows = (await db.execute(select(TradeRecord.status).where(
                TradeRecord.strategy_key == "guard-test"))).scalars().all()
            if clear:
                await db.execute(delete(TradeRecord).where(TradeRecord.strategy_key == "guard-test"))
            return rows
    with TestClient(main.app) as client:
        asyncio.run(records(add=True))
        reason = client.get("/api/system/status").json()["trader_reason"]
        reply = client.post("/api/kill")
        assert asyncio.run(records(clear=True)) == ["open", "open"]
    body = reply.json()
    assert reply.status_code == 200 and body["fully_flat"] is False
    assert body["nothing_sent"] == reason and "can't send orders" in reason
    assert body["trades_closed"] == 0 and body["strategies_stopped"] == []
    assert body["followup"] == body["followup_alerted"] == []
    assert "nothing was sent" in body["flatten"]["error"]


def test_a_kill_that_can_send_has_no_nothing_sent(live_service, quiet_startup, monkeypatch):
    with TestClient(main.app) as client:
        assert "nothing_sent" not in client.post("/api/kill").json()


# --- the proof: no test can reach Alpaca -------------------------------------------------------------
LIVE_ID, LIVE_SECRET = "AKMADEUPMADEUPMADEUP", "livemadeupmadeup"


@pytest.mark.expects_blocked_network
@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.asyncio
async def test_even_an_armed_test_with_keys_cannot_reach_alpaca(keys, armed, monkeypatch, mode):
    """Armed, made-up keys, the switch on, the REAL HTTP transport for every write: each way
    to place or cancel an order gets as far as its own write and is stopped at the first name
    lookup. The headers are checked first: if the block ever failed, what got out would carry
    no real key."""
    from app.db import init_db
    await init_db()
    host, key, secret = HOST, "PKMADEUPMADEUPMADEUP", "madeupmadeupmadeup"
    if mode == "live":
        host, key, secret = "api.alpaca.markets", LIVE_ID, LIVE_SECRET
        monkeypatch.setenv(am.ENV, "live")
        monkeypatch.setenv(am.LIVE_KEY_ID, key)
        monkeypatch.setenv(am.LIVE_SECRET, secret)
        am.reset()
    assert ac.headers() == {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    assert not am.live_file_path().exists()
    assert type(asyncio.get_running_loop()).__module__.split(".")[0] == "asyncio"
    writes = []

    class ScriptedReads(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            self.real = REAL_TRANSPORT(*args, **kwargs)

        async def handle_async_request(self, req):
            if req.method == "GET":
                return _account(req)
            writes.append(req.method)
            return await self.real.handle_async_request(req)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", ScriptedReads)
    monkeypatch.setattr(orders, "_CANCEL_WAIT", 0)
    monkeypatch.setattr(orders, "_FLATTEN_WAIT", 0)
    assert ac.trading_base() == f"https://{host}"       # nothing else is in the way
    await ac.aclose()

    async def fly_day(key, day):            # or the fly's order stops at its missing cutoff
        return {"close_time": datetime(2099, 1, 1, tzinfo=timezone.utc)}
    from app.strategies.iron_fly import store as fly_store
    monkeypatch.setattr(fly_store, "get_session", fly_day)
    refused, sent = {}, {}

    def before():
        _net_guard.attempts.clear()
        writes.clear()

    def after(name):
        refused[name], sent[name] = set(_net_guard.attempts), sorted(set(writes))
    for name, result in await _every_order_call(before, after):
        if isinstance(result, dict):
            assert not result.get("transmitted"), (name, result)
    # Each one got as far as its own write, and only Alpaca was tried.
    deletes = {"cancel symbol", "cancel one", "fly cancel", "spread cancel", "raw delete"}
    assert sent == {name: ["DELETE", "POST"] if name == "flatten" else
                    ["DELETE"] if name in deletes else ["POST"] for name in refused}
    assert refused == {name: {f"socket.getaddrinfo {host}"} for name in refused}
    assert len(refused) == 14
    for method, path in (("POST", "/v2/orders"), ("DELETE", "/v2/orders/x")):
        _net_guard.attempts.clear()
        with pytest.raises(Exception, match="tests may not use the network"):
            await ac.request(method, path)
        assert _net_guard.attempts, method
    await ac.aclose()


@pytest.mark.expects_blocked_network
def test_the_network_guard_blocks_names_and_addresses_this_machine_included():
    """A local proxy could carry a request out; the live service listens on 127.0.0.1."""
    import socket
    for host in ("example.com", b"example.com", "localhost"):
        with pytest.raises(_net_guard.NetworkBlocked):
            socket.getaddrinfo(host, 443)
    for address in (("192.0.2.1", 443), ("127.0.0.1", 8765)):
        with socket.socket() as s, pytest.raises(_net_guard.NetworkBlocked):
            s.connect(address)
    with pytest.raises(ImportError):
        import uvloop  # noqa: F401 - it would connect behind the guard's back
    with pytest.raises(_net_guard.NetworkBlocked):
        socket.getnameinfo(("192.0.2.1", 443), 0)
    with socket.socket(socket.AF_UNIX) as s, pytest.raises(_net_guard.NetworkBlocked):
        s.connect("/var/run/made-up.sock")


def test_a_child_process_has_the_same_network_block(tmp_path):
    """If the gate ever broke, a child must not be able to reach Alpaca either."""
    from tests._subprocess import start_python
    code = ("import socket\n"
            "for what in (lambda: socket.getaddrinfo('example.com', 443),\n"
            "             lambda: socket.create_connection(('192.0.2.1', 443), 1),\n"
            "             lambda: socket.create_connection(('127.0.0.1', 8765), 1)):\n"
            "    try:\n"
            "        what()\n"
            "    except OSError as exc:\n"
            "        print(type(exc).__name__, flush=True)\n"
            "try:\n"
            "    import uvloop\n"
            "except ImportError:\n"
            "    print('no uvloop', flush=True)\n")
    expected = ["NetworkBlocked"] * 3 + ["no uvloop"]
    assert run_python(code).stdout.split("\n")[:-1] == expected
    with (tmp_path / "out").open("w") as out:
        assert start_python(code, out=out).wait(timeout=60) == 0
    assert (tmp_path / "out").read_text().split("\n")[:-1] == expected


@pytest.mark.asyncio
async def test_a_write_from_a_broken_gate_still_stays_inside_the_child():
    """The gate itself removed: the child's order dies at the name lookup."""
    out = run_python("import asyncio\nfrom app.broker import alpaca_client as ac\n"
                     "ac.trading_base = lambda: 'https://paper-api.alpaca.markets'\n"
                     "try:\n    asyncio.run(ac.request('POST', '/v2/orders', json={}))\n"
                     "except Exception as exc:\n    print(exc)\n",
                     APCA_API_KEY_ID="PKMADEUPMADEUPMADEUP", APCA_API_SECRET_KEY="madeup")
    assert "tests may not use the network" in out.stdout, out.stdout + out.stderr


CHILD = """
import asyncio, sys
from app.broker import alpaca_client as ac
from app.engine import order_arming
async def go():
    if sys.argv[1] == "app":
        import app.main as main
        async with main.lifespan(main.app):
            print("ARMED", order_arming.is_armed())
            await write()
    else:
        await write()
async def write():
    try:
        await ac.request("POST", "/v2/orders", json={})
    except ac.NotArmedError as exc:
        print("REFUSED", exc)
asyncio.run(go())
"""


@pytest.mark.parametrize("how, drop", [("module", ()), ("app", ()),
                                       ("app", (trader_lock.OPT_OUT_ENV,))],
                         ids=["module", "app", "app with the lock free"])
def test_a_subprocess_starts_unarmed(tmp_path, monkeypatch, how, drop):
    """A child can't write, even when the test that starts it is playing the live service and
    the trader lock is free."""
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    out = run_python(CHILD, how, drop=drop, ENABLE_LIVE_ORDERS="true",
                     DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/child.db",
                     APCA_API_KEY_ID="PKMADEUPMADEUPMADEUP", APCA_API_SECRET_KEY="madeup")
    assert "REFUSED this process can't send orders" in out.stdout, out.stdout + out.stderr
    assert "ARMED True" not in out.stdout
