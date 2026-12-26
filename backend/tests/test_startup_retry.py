"""Startup waits out a passing failure of the account check instead of losing the day
(ADR-0029 section 4), and a restart can always end that wait at once."""
import asyncio
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.broker import account_mode as am
from app.broker import alpaca_client as ac
from app.engine import startup_retry as sr
from tests.test_live_mode import GOOD, live

BACKEND = Path(__file__).resolve().parents[1]


# --- which failures are retried: through the real Alpaca client -------------------------
async def _check(monkeypatch, tmp_path, answer):
    live(monkeypatch)
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(answer)
        return real(*a, **kw)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/live.db")
    try:
        return await am.startup_check(engine)
    finally:
        await engine.dispose()


def _raises(exc):
    def answer(req):
        raise exc
    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    _raises(httpx.ConnectError("no network")),               # DNS, refused, TLS
    _raises(httpx.ReadTimeout("slow")),
    lambda r: httpx.Response(429, json={"message": "too many requests"}),
    lambda r: httpx.Response(500, json={"message": "internal"}),
    lambda r: httpx.Response(503, text="<html>down</html>"),
    lambda r: httpx.Response(401, text="<html>Sign in to the Wi-Fi</html>"),
    lambda r: httpx.Response(403, text="blocked by proxy"),
    lambda r: httpx.Response(302, headers={"location": "http://portal.test/"}),
    lambda r: httpx.Response(200, text="<html>Sign in to the Wi-Fi</html>"),
    lambda r: httpx.Response(200, json=[]),
    lambda r: httpx.Response(200, json={}),
    lambda r: httpx.Response(200),
    lambda r: httpx.Response(200, json={"status": "error"}),
    lambda r: httpx.Response(408, json={"message": "timeout"}),
    lambda r: httpx.Response(403, json="error code 403"),
    lambda r: httpx.Response(403, json=["message", "code"]),
], ids=["connect", "timeout", "429", "500", "503", "401-portal", "403-proxy", "302",
        "200-portal", "200-list", "200-empty-object", "200-empty", "200-other-json", "408",
        "403-json-text", "403-json-list"])
async def test_a_passing_failure_is_marked_for_retry(monkeypatch, tmp_path, answer):
    why = await _check(monkeypatch, tmp_path, answer)
    assert isinstance(why, am.Passing) and "wrong keys" not in why
    assert not isinstance(why, am.Brief)                     # waited for without limit


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, words", [
    (lambda r: httpx.Response(401, json={"message": "unauthorized."}), "wrong keys"),
    (lambda r: httpx.Response(403, json={"code": 40310000, "message": "forbidden."}), "wrong keys"),
    (lambda r: httpx.Response(403, json={"code": 40310000, "message": ""}), "wrong keys"),
    (lambda r: httpx.Response(400, json={"message": "bad"}), "Alpaca refused the request"),
    (lambda r: httpx.Response(404, json={"message": "gone"}), "Alpaca refused the request"),
    (lambda r: httpx.Response(422, json={"code": 1}), "Alpaca refused the request"),
    (lambda r: httpx.Response(200, json={**GOOD, "status": "ACCOUNT_CLOSED"}), "not active"),
    (lambda r: httpx.Response(200, json={**GOOD, "account_number": "PA1234"}), "paper account"),
    (lambda r: httpx.Response(200, json={**GOOD, "options_trading_level": 1}), "level is 1"),
], ids=["401", "403", "403-no-text", "400", "404", "422", "closed", "paper", "level"])
async def test_a_clear_answer_from_alpaca_is_a_refusal(monkeypatch, tmp_path, answer, words):
    why = await _check(monkeypatch, tmp_path, answer)
    assert words in why and not isinstance(why, am.Passing)


@pytest.mark.asyncio
async def test_local_setup_problems_are_refusals(monkeypatch, tmp_path):
    def never(req):
        raise AssertionError("asked Alpaca")
    monkeypatch.setenv(am.LIVE_KEY_ID, "x")
    live(monkeypatch)
    monkeypatch.setenv(am.LIVE_KEY_ID, "KEY\u2019")               # a pasted curly quote
    am.reset()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/a.db")
    why = await am.startup_check(engine)
    assert "characters" in why and "KEY" not in why and not isinstance(why, am.Passing)
    monkeypatch.setenv(am.ENV, "prod")
    assert not isinstance(await am.startup_check(engine), am.Passing)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_busy_database_is_retried_and_a_broken_one_refused(monkeypatch, tmp_path):
    import sqlite3
    monkeypatch.delenv(am.ENV, raising=False)
    path = tmp_path / "busy.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("CREATE TABLE t (x)")
    holder.execute("BEGIN EXCLUSIVE")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 0.05})
    busy = await am.startup_check(engine)
    holder.close()
    await engine.dispose()
    assert "could not be read" in busy and isinstance(busy, am.Brief)
    (tmp_path / "bad.db").write_text("this is not a database, " * 100)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bad.db")
    broken = await am.startup_check(engine)
    await engine.dispose()
    assert "could not be read" in broken and not isinstance(broken, am.Passing)
    # Readable, but its table isn't the app's: it never clears either.
    other = sqlite3.connect(tmp_path / "other.db")
    other.execute("CREATE TABLE app_meta (something TEXT)")
    other.commit()
    other.close()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/other.db")
    wrong = await am.startup_check(engine)
    await engine.dispose()
    assert "could not be read" in wrong and not isinstance(wrong, am.Passing)


@pytest.mark.asyncio
async def test_a_crash_and_an_account_being_updated_are_retried_only_briefly(monkeypatch, tmp_path):
    def crash(req):
        raise KeyError("a bug of ours")
    assert isinstance(await _check(monkeypatch, tmp_path, crash), am.Brief)
    updating = lambda r: httpx.Response(200, json={**GOOD, "status": "ACCOUNT_UPDATED"})  # noqa: E731
    am.reset()
    assert isinstance(await _check(monkeypatch, tmp_path, updating), am.Brief)

    async def boom(engine):
        raise RuntimeError("a bug of ours")
    monkeypatch.setattr(am, "_checks", boom)
    assert isinstance(await am.startup_check(None), am.Brief)


# --- the wait ------------------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    """A clock only the retry's own sleeps move; collects waits and alerts."""
    state = {"t": 0.0, "slept": [], "alerts": []}

    async def sleep(s):
        state["slept"].append(s)
        state["t"] += s

    class Time:
        monotonic = staticmethod(lambda: state["t"])

    class Aio:
        def __getattr__(self, name):
            return sleep if name == "sleep" else getattr(asyncio, name)

    async def send_alert(kind, message, data=None):
        state["alerts"].append(message)
    monkeypatch.setattr(sr, "time", Time)
    monkeypatch.setattr(sr, "asyncio", Aio())
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    return state


@pytest.mark.asyncio
async def test_a_long_outage_then_a_good_check_starts_with_one_alert(clock):
    def due():
        return None if clock["t"] >= 3 * 3600 else am.Passing("no network")

    async def check():
        return due()
    assert await sr.wait_for_check(check) is None
    assert clock["t"] >= 3 * 3600
    assert clock["slept"][:6] == [5, 10, 20, 40, 60, 60] and max(clock["slept"]) == 60
    assert len(clock["alerts"]) == 1 and "no network" in clock["alerts"][0]


@pytest.mark.asyncio
async def test_a_fault_that_is_not_the_network_is_refused_after_three_minutes(clock):
    """The dashboard then answers and says why, as before the retry existed."""
    async def check():
        return am.Brief("the database is locked")
    why = await sr.wait_for_check(check)
    assert not isinstance(why, am.Passing) and why.startswith("the database is locked; still so")
    assert 180 <= clock["t"] <= 240 and clock["alerts"] == []


@pytest.mark.asyncio
async def test_a_brief_fault_that_clears_starts_normally(clock):
    async def check():
        return None if clock["t"] >= 100 else am.Brief("the database is locked")
    assert await sr.wait_for_check(check) is None


@pytest.mark.asyncio
async def test_a_long_outage_does_not_use_up_the_brief_faults_time(clock):
    """Hours without the network, then a database locked for a minute: still starts."""
    async def check():
        if clock["t"] < 7200:
            return am.Passing("no network")
        return am.Brief("the database is locked") if clock["t"] < 7260 else None
    assert await sr.wait_for_check(check) is None


@pytest.mark.asyncio
async def test_a_short_blip_never_alerts(clock):
    results = iter([am.Passing("blip"), am.Passing("blip"), None])

    async def check():
        return next(results)
    assert await sr.wait_for_check(check) is None and clock["alerts"] == []


@pytest.mark.asyncio
async def test_a_refusal_is_never_retried_also_after_a_wait(clock):
    async def refused():
        return "wrong keys"
    assert await sr.wait_for_check(refused) == "wrong keys" and clock["slept"] == []
    results = iter([am.Passing("no network"), "wrong keys"])

    async def later():
        return next(results)
    assert await sr.wait_for_check(later) == "wrong keys" and clock["slept"] == [5]


@pytest.mark.asyncio
async def test_a_hung_request_is_cut_off_and_retried(monkeypatch):
    monkeypatch.setattr(sr, "TRY_TIMEOUT", 0.02)
    monkeypatch.setattr(sr, "WAITS", (0.0,))
    calls = []

    async def check():
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(3600)
        return None
    assert await asyncio.wait_for(sr.wait_for_check(check), 5) is None and len(calls) == 2


@pytest.mark.asyncio
async def test_a_failing_alert_never_stops_the_wait(clock, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("no table yet")
    monkeypatch.setattr("app.services.alerts.send_alert", boom)

    async def check():
        return None if clock["t"] >= 900 else am.Passing("no network")
    assert await sr.wait_for_check(check) is None


@pytest.mark.asyncio
async def test_the_earlier_signal_handlers_come_back():
    before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)

    async def check():
        assert signal.getsignal(signal.SIGTERM) != before[0]
        return None
    await sr.wait_for_check(check)
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == before


@pytest.mark.asyncio
async def test_a_signal_that_came_before_the_wait_still_counts(monkeypatch):
    """uvicorn catches signals while it imports the app and only notes them."""
    class Server:
        should_exit = True

        def handle_exit(self, sig, frame):
            pass
    old = signal.signal(signal.SIGTERM, Server().handle_exit)
    try:
        async def check():
            await asyncio.sleep(3600)
        with pytest.raises(sr.StartupStopped):
            await asyncio.wait_for(sr.wait_for_check(check), 5)
    finally:
        signal.signal(signal.SIGTERM, old)


@pytest.mark.asyncio
async def test_the_lock_is_released_even_if_closing_alpaca_fails(monkeypatch):
    from app import main
    from app.engine import trader_lock
    released = []

    async def stopped(check):
        released.clear()                                # taking the lock resets it first
        raise sr.StartupStopped("stopped while waiting to start")

    async def boom():
        raise RuntimeError("close failed")
    monkeypatch.setattr(sr, "wait_for_check", stopped)
    monkeypatch.setattr(ac, "aclose", boom)
    monkeypatch.setattr(trader_lock, "release", lambda: released.append(1))
    with pytest.raises(sr.StartupStopped):
        async with main.lifespan(main.app):
            pass
    assert released == [1]


@pytest.mark.asyncio
async def test_the_refusal_alert_says_a_restart_is_needed_and_kill_does_not_work(monkeypatch):
    from app.engine import trader_lock
    sent = []

    async def send_alert(kind, message, data=None):
        sent.append(message)
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    monkeypatch.setattr(trader_lock, "force_observer", lambda reason: None)
    await am.refuse_trading("the database is locked; still so after 3 minutes of retries")
    assert "still so after 3 minutes" in sent[0]
    assert "Kill doesn't work until the service is restarted" in sent[0]


# --- a real process, a real signal ---------------------------------------------------
SERVER = """
import asyncio, sys, uvicorn
from app.broker import account_mode as am
async def check(engine):
    if sys.argv[2] == "hung":
        print("HUNG", flush=True)
        await asyncio.sleep(3600)
    return am.Passing("no network")
am.startup_check = check
uvicorn.run("app.main:app", host="127.0.0.1", port=int(sys.argv[1]))
"""


@pytest.mark.parametrize("how, sig", [("waiting", signal.SIGTERM), ("hung", signal.SIGTERM),
                                      ("waiting", signal.SIGINT)])
def test_a_real_signal_ends_the_wait_and_frees_the_lock(tmp_path, how, sig):
    from app.engine import trader_lock
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"sqlite+aiosqlite:///{tmp_path}/s.db"
    env = {k: v for k, v in os.environ.items() if k != trader_lock.OPT_OUT_ENV}
    log = tmp_path / "out.log"
    with log.open("w") as out:
        proc = subprocess.Popen([sys.executable, "-c", SERVER, str(port), how], cwd=BACKEND,
                                env={**env, "DATABASE_URL": url}, stdout=out, stderr=out)
    try:
        ready = "HUNG" if how == "hung" else "Startup is waiting"
        deadline = time.monotonic() + 60
        while ready not in log.read_text() and time.monotonic() < deadline:
            assert proc.poll() is None, log.read_text()
            time.sleep(0.05)
        path = trader_lock.lock_path_for(url)
        with open(path) as f, pytest.raises(BlockingIOError):         # held while it waits
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        t0 = time.monotonic()
        proc.send_signal(sig)
        proc.wait(timeout=10)
        assert time.monotonic() - t0 < 5, log.read_text()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    text = log.read_text()
    assert "Told to stop while waiting to start" in text
    assert "Uvicorn running" not in text and "Database initialized" not in text
    with open(path) as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not (tmp_path / "s.db").exists()                 # it never got to the database
