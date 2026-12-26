"""Single-trader lock: a second backend on the same DB is an observer and never trades.

The test package sets TRADER_LOCK=off so ordinary tests never touch the lock; these
tests turn it back on explicitly."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.broker import alpaca_client as ac
from app.broker import orders
from app.config import get_settings
from app.engine import trader_lock
from app.engine.manager import engine_manager

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def lock_on(monkeypatch):
    """The live service's process with the lock enabled, no startup wait, state reset
    before and after."""
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")        # only it is armed to trade (ADR-0029)
    monkeypatch.delenv(trader_lock.OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(trader_lock, "ACQUIRE_WAIT_SECONDS", 0.0)
    trader_lock.release()
    yield trader_lock.lock_path_for(get_settings().database_url)
    trader_lock.release()


@pytest.fixture
def startup_spies(monkeypatch):
    """Record the startup actions that can send orders, without running them."""
    calls = []

    async def recovery():
        calls.append("recovery")

    async def resume():
        calls.append("resume")
    monkeypatch.setattr(main, "_startup_recovery", recovery)
    monkeypatch.setattr(main, "_resume_active_workers", resume)
    return calls


def _hold(path: str) -> int:
    """Hold the trader lock through a separate open file description (as another
    process would)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.ftruncate(fd, 0)
    os.write(fd, b"pid 99999 since test\n")
    return fd


def _free(path: str) -> bool:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


@pytest.fixture
def routing_on(monkeypatch):
    """Order routing fully enabled with fake keys; any Alpaca request fails the test."""
    s = get_settings()
    monkeypatch.setattr(s, "enable_live_orders", True)
    monkeypatch.setattr(s, "apca_api_key_id", "PKTEST")
    monkeypatch.setattr(s, "apca_api_secret_key", "sec")

    async def no_request(*args, **kwargs):
        raise AssertionError(f"observer sent an Alpaca request: {args}")
    monkeypatch.setattr(ac, "request", no_request)


def test_lock_path_is_next_to_sqlite_db_and_skipped_otherwise(tmp_path):
    db = tmp_path / "x.db"
    assert trader_lock.lock_path_for(f"sqlite+aiosqlite:///{db}") == \
        os.path.realpath(db) + ".trader.lock"
    assert trader_lock.lock_path_for("postgresql+asyncpg://u:p@db/trading") is None
    assert trader_lock.lock_path_for("sqlite+aiosqlite:///:memory:") is None
    assert trader_lock.lock_path_for("sqlite+aiosqlite://") is None


def test_default_state_is_trader():
    trader_lock.release()
    assert not trader_lock.is_observer()
    assert trader_lock.health() == {"trader": True}
    assert orders._observer_blocked() is None


def test_first_instance_takes_lock_and_releases_it_on_shutdown(lock_on, startup_spies):
    path = lock_on
    with TestClient(main.app) as client:
        health = client.get("/health").json()
        assert health["trader"] is True and "trader_reason" not in health
        assert not trader_lock.is_observer()
        assert not _free(path), "the running instance must hold the trader lock"
        assert startup_spies == ["recovery", "resume"]   # trader startup unchanged
        assert orders._observer_blocked() is None
    assert _free(path), "the lock must be released after shutdown"
    assert not trader_lock.is_observer()


def test_second_instance_is_observer(lock_on, startup_spies, routing_on):
    path = lock_on
    holder = _hold(path)
    try:
        with TestClient(main.app) as client:
            health = client.get("/health").json()
            assert health["trader"] is False and "trader_reason" not in health   # ADR-0023
            status = client.get("/api/system/status").json()
            assert "another backend holds the trader lock" in status["trader_reason"]
            assert "pid 99999" in status["trader_reason"]
            assert startup_spies == []                 # no recovery, no worker resume
            assert engine_manager.running_workers() == []

            # Mutating requests are refused before any route runs.
            r = client.post("/api/strategies/qqq_credit_spread/activate")
            assert r.status_code == 503 and "trader lock" in r.json()["detail"]
            r = client.put("/api/strategies/strategy_1/direction", json={"direction": "long"})
            assert r.status_code == 503
            # Reads still work.
            assert client.get("/api/strategies/live-positions").status_code == 200
        # The other holder still owns the lock; this instance never took it.
        assert not _free(path)
    finally:
        os.close(holder)
    assert not trader_lock.is_observer()   # shutdown resets to the default state


@pytest.mark.asyncio
async def test_observer_refuses_every_order_path(lock_on, routing_on):
    holder = _hold(lock_on)
    try:
        await trader_lock.acquire(get_settings().database_url)
        assert trader_lock.is_observer()
        detail = trader_lock.OBSERVER_DETAIL
        results = [
            await orders.submit_equity_order("SPY", "enter_long", 1),
            await orders.submit_bracket_order("SPY", "long", 1, 100.0, 99.0, 102.0),
            await orders.submit_option_order("QQQ261204P00500000", "sell", 1, limit_price=1.0,
                                             position_intent="sell_to_open"),
            await orders.submit_combo_order("QQQ", [{"expiry": __import__("datetime").date(2026, 12, 4),
                                                     "strike": 500, "right": "P",
                                                     "action": "SELL"}], net_price=1.0),
            await orders._transmit({"symbol": "SPY"}, "ref-x", "test"),
        ]
        for out in results:
            assert out["transmitted"] is False and out["detail"] == detail, out
        assert (await orders.cancel_symbol_orders("SPY"))["detail"] == detail
        with pytest.raises(RuntimeError, match="trader lock"):
            await orders.flatten_all()
        with pytest.raises(ac.TraderLockError):
            ac.trading_base()
        # Simulated (routing off) fills are refused too: an observer does nothing.
        get_settings().enable_live_orders = False
        out = await orders.submit_equity_order("SPY", "enter_long", 1)
        assert out["transmitted"] is False and out["detail"] == detail
    finally:
        trader_lock.release()
        os.close(holder)


@pytest.mark.asyncio
async def test_observer_never_starts_a_worker(lock_on):
    holder = _hold(lock_on)
    started = []

    async def worker():
        started.append(True)
    try:
        await trader_lock.acquire(get_settings().database_url)
        await engine_manager.start_worker("observer_test", worker())
        assert not engine_manager.is_running("observer_test")
        assert started == []
    finally:
        trader_lock.release()
        os.close(holder)


def test_opt_out_env_skips_the_lock(monkeypatch, startup_spies):
    monkeypatch.setenv(trader_lock.OPT_OUT_ENV, "off")
    path = trader_lock.lock_path_for(get_settings().database_url)
    holder = _hold(path)
    try:
        with TestClient(main.app) as client:
            health = client.get("/health").json()
            assert not trader_lock.is_observer()            # it ignores the other holder...
            assert health["trader"] is False and "trader_note" not in health
            # ...but switching the lock off never arms a process (ADR-0029)
            assert "disabled" in client.get("/api/system/status").json()["trader_note"]
    finally:
        os.close(holder)
        trader_lock.release()


def test_other_process_sees_observer_while_first_instance_trades(lock_on, routing_on, armed):
    """A real second process on the same DB file comes up as an observer; the first
    (this process) keeps the lock and its order gate stays open."""
    import asyncio
    asyncio.run(trader_lock.acquire(get_settings().database_url))
    try:
        assert not trader_lock.is_observer()
        script = (
            "import json\n"
            "import app.engine.trader_lock as tl\n"
            "tl.ACQUIRE_WAIT_SECONDS = 0\n"
            "from fastapi.testclient import TestClient\n"
            "from app.main import app\n"
            "with TestClient(app) as c:\n"
            "    print('HEALTH=' + json.dumps(c.get('/health').json()))\n"
            "    print('STATUS=' + json.dumps(c.get('/api/system/status').json()))\n"
        )
        env = {k: v for k, v in os.environ.items() if k != trader_lock.OPT_OUT_ENV}
        env.update(APCA_API_KEY_ID="", APCA_API_SECRET_KEY="", ENABLE_LIVE_ORDERS="false",
                   TT_PROVIDER_SECRET="", TT_REFRESH_TOKEN="")
        proc = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=env,
                              capture_output=True, text=True, timeout=120)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("HEALTH=")), None)
        assert line, proc.stdout + proc.stderr
        health = json.loads(line[len("HEALTH="):])
        assert health["trader"] is False, health
        status = json.loads(next(l for l in proc.stdout.splitlines()
                                 if l.startswith("STATUS="))[len("STATUS="):])
        assert f"pid {os.getpid()}" in status["trader_reason"]
        # The first instance is unaffected.
        assert not trader_lock.is_observer()
        assert orders._observer_blocked() is None
        assert orders._paper_lock_blocked() is None
    finally:
        trader_lock.release()


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def send_alert(kind, message, data=None):
        sent.append((kind, message, data))
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    return sent


def test_observer_start_alerts_once(lock_on, startup_spies, alerts):
    holder = _hold(lock_on)
    try:
        with TestClient(main.app) as client:
            client.get("/health")
            client.get("/health")
        assert len(alerts) == 1
        kind, message, data = alerts[0]
        assert kind == "trader_lock_observer"
        assert "OBSERVER" in message and "pid 99999" in message
        assert data == {"pid": os.getpid()}
    finally:
        os.close(holder)


def test_trader_start_does_not_alert(lock_on, startup_spies, alerts):
    with TestClient(main.app):
        pass
    assert alerts == []


def test_a_failing_alert_never_stops_an_observer_start(lock_on, startup_spies, monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("alert channel down")
    monkeypatch.setattr("app.services.alerts.send_alert", broken)
    holder = _hold(lock_on)
    try:
        with TestClient(main.app) as client:
            assert client.get("/health").json()["trader"] is False
    finally:
        os.close(holder)


def test_observer_alert_is_an_error_level_journal_kind():
    from app.services import alerts as alerts_mod
    assert "trader_lock_observer" in alerts_mod._ERROR_KINDS


def test_a_hung_alert_channel_never_stalls_an_observer_start(lock_on, startup_spies, monkeypatch):
    import asyncio

    async def hang(*a, **k):
        await asyncio.sleep(3600)
    monkeypatch.setattr("app.services.alerts.send_alert", hang)
    monkeypatch.setattr(main, "OBSERVER_ALERT_TIMEOUT", 0.05)
    holder = _hold(lock_on)
    try:
        with TestClient(main.app) as client:
            assert client.get("/health").json()["trader"] is False
    finally:
        os.close(holder)
