"""ADR-0030: the status says which commit runs and which is released, and a problem is
alerted once per start. The launcher's values are checked, never echoed."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app import release as rel
from app.services import alerts

A, B = "a" * 40, "b" * 40


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (rel.RUNNING, rel.RECORDED, rel.PROBLEM):
        monkeypatch.delenv(name, raising=False)


def _set(monkeypatch, running="", recorded="", problem=""):
    for name, value in ((rel.RUNNING, running), (rel.RECORDED, recorded), (rel.PROBLEM, problem)):
        monkeypatch.setenv(name, value)


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def send_alert(kind, message, data=None):
        out.append((kind, message))
    monkeypatch.setattr(alerts, "send_alert", send_alert)
    return out


CASES = [
    ("", "", "", None, None, None),                             # exported but empty
    (A, A, "", A, A, None),                                     # normal
    (A, B, "", A, B, "commit_mismatch"),
    (A, "", "record_missing", A, None, "record_missing"),
    (A, "", "record_unusable", A, None, "record_unusable"),
    (A, B, "record_unusable", A, B, "record_unusable"),
    (A, A, "something_new", A, A, "unknown"),                   # a newer launcher's code
    (A, A, "<b>rm -rf</b>\nx", A, A, "unknown"),                # never echoed
    (A[:7], A, "", None, A, "unknown"),                         # a short id is no proof
    (A.upper(), A, "", None, A, "unknown"),
    (A + "\n" + B, A, "", None, A, "unknown"),
    (A, "", "", A, None, "unknown"),                            # half a report
    ("", A, "", None, A, "unknown"),
]


@pytest.mark.parametrize("running, recorded, problem, r, c, p", CASES)
def test_what_the_launcher_reports(monkeypatch, sent, running, recorded, problem, r, c, p):
    _set(monkeypatch, running, recorded, problem)
    assert rel.release() == {"running": r, "recorded": c, "problem": p}
    asyncio.run(rel.alert_problem())
    assert len(sent) == (0 if p is None else 1)
    if p:
        assert sent[0][0] == "release_problem" and rel.PROBLEMS[p] in sent[0][1]
        assert "rm -rf" not in sent[0][1]


def test_without_a_launcher_everything_is_null_and_quiet(sent):
    assert rel.release() == {"running": None, "recorded": None, "problem": None}
    asyncio.run(rel.alert_problem())
    assert sent == []


def test_the_status_route_carries_exactly_these_fields(monkeypatch):
    from app.main import app
    _set(monkeypatch, A, B)
    body = TestClient(app).get("/api/system/status").json()
    assert body["release"] == {"running": A, "recorded": B, "problem": "commit_mismatch"}
    assert A not in str(TestClient(app).get("/health").json())       # /health is public


def test_one_alert_per_start(monkeypatch, sent):
    from app.main import app
    _set(monkeypatch, A, "", "record_missing")
    with TestClient(app) as client:
        client.get("/api/system/status")
        client.get("/api/system/status")
    found = [m for kind, m in sent if kind == "release_problem"]
    assert len(found) == 1 and "Running aaaaaaa, released not known" in found[0]


def test_an_observer_start_alerts_too_and_once(monkeypatch, sent):
    """The live service that may not trade is exactly when someone needs to know."""
    from app.broker import account_mode
    from app.engine import trader_lock
    from app.main import app

    async def refused(engine):
        return "a made-up refusal"
    monkeypatch.setattr(account_mode, "startup_check", refused)
    _set(monkeypatch, A, B)
    try:
        with TestClient(app) as client:
            assert client.get("/health").json()["trader"] is False
            assert client.get("/api/system/status").json()["release"]["problem"] == "commit_mismatch"
    finally:
        trader_lock.release()
    assert [k for k, _ in sent].count("release_problem") == 1
    assert "account_mode_check" in [k for k, _ in sent]


def test_an_observer_with_the_right_version_stays_quiet(monkeypatch, sent):
    from app.broker import account_mode
    from app.engine import trader_lock
    from app.main import app

    async def refused(engine):
        return "a made-up refusal"
    monkeypatch.setattr(account_mode, "startup_check", refused)
    _set(monkeypatch, A, A)
    try:
        with TestClient(app):
            pass
    finally:
        trader_lock.release()
    assert "release_problem" not in [k for k, _ in sent]


def test_a_failing_alert_never_stops_startup(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(alerts, "send_alert", boom)
    _set(monkeypatch, A, B)
    asyncio.run(rel.alert_problem())


def test_the_alert_is_an_error_in_the_journal():
    assert "release_problem" in alerts._ERROR_KINDS
