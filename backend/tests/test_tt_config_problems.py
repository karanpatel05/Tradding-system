"""Tastytrade settings problems are named plainly, never silently None (12-23)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app import settings_file
from app.broker import status as st
from app.config import get_settings

SECRET = "s3cr3t-value-never-shown"
TOKEN = "r3fr3sh-value-never-shown"


@pytest.fixture
def env(monkeypatch, tmp_path):
    path = tmp_path / "settings.env"
    monkeypatch.setenv("APP_ENV_FILE", str(path))
    s = get_settings()
    monkeypatch.setattr(s, "tt_provider_secret", "")
    monkeypatch.setattr(s, "tt_refresh_token", "")
    return path


def test_a_quote_inside_a_value_is_named_not_silent(env):
    env.write_text(f"TT_PROVIDER_SECRET='{SECRET}'oops'\nTT_REFRESH_TOKEN={TOKEN}\n")
    assert settings_file.unparsable_keys(st.TT_KEYS) == ["TT_PROVIDER_SECRET"]
    problem = st.config_problem()
    assert "TT_PROVIDER_SECRET unparsable in .env" in problem and "API tab" in problem
    assert SECRET not in problem and TOKEN not in problem


def test_a_good_file_has_no_unparsable_keys(env):
    env.write_text(f"TT_PROVIDER_SECRET={SECRET}\nexport TT_REFRESH_TOKEN='{TOKEN}'\n")
    assert settings_file.unparsable_keys(st.TT_KEYS) == []


def test_missing_settings_are_named(env):
    env.write_text("OTHER=1\n")
    problem = st.config_problem()
    assert "TT_PROVIDER_SECRET" in problem and "TT_REFRESH_TOKEN" in problem
    assert "missing" in problem


def test_an_unparsable_setting_is_a_rejection_that_alerts_at_once(env):
    env.write_text(f"TT_PROVIDER_SECRET='{SECRET}'oops'\n")
    result = asyncio.run(st._do_probe(force=True))
    assert result.startswith("rejected: ") and "unparsable" in result
    assert st.result_kind(result) == "grant"              # alerted without waiting
    assert SECRET not in result


def test_never_configured_is_still_just_off(env):
    env.write_text("")
    assert asyncio.run(st._do_probe(force=True)) is None


@pytest.mark.parametrize("raw,expect", [
    ("rejected: Couldn't parse response: {'error_code': 'invalid_client'}",
     "Client secret mismatch: the secret doesn't match the refresh token's OAuth app"),
    ("rejected: Couldn't parse response: {'error_code': 'invalid_grant', "
     "'error_description': 'Grant revoked'}", "grant was revoked or expired"),
    (st.TIMEOUT_RESULT, "didn't answer in time"),
    ("rejected: <HTML>An error occurred", "not answering normally"),
])
def test_rejections_are_explained(raw, expect):
    assert expect in st.explain(raw)
    assert st.explain("ok") is None and st.explain(None) is None


def test_a_mismatched_secret_alerts_at_once(monkeypatch):
    assert st.result_kind("rejected: {'error_code': 'invalid_client'}") == "grant"


def test_the_status_route_gives_a_reason_not_none(env, monkeypatch):
    from app.main import app
    env.write_text(f"TT_PROVIDER_SECRET='{SECRET}'oops'\n")

    async def probe(force=False):
        return None
    from app.auth import routes
    monkeypatch.setattr(routes, "probe", probe)
    body = TestClient(app).get("/api/auth/status").json()
    assert body["connected"] is False
    assert "unparsable in .env" in body["detail"] and "unparsable in .env" in body["reason"]
    tt = TestClient(app).get("/api/auth/tastytrade").json()
    assert "unparsable in .env" in tt["problem"]
    assert SECRET not in str(body) + str(tt)


def test_saving_a_value_with_a_quote_is_refused(env, monkeypatch):
    """The save route never writes a quote: the settings writer refuses it (422)."""
    with pytest.raises(ValueError):
        settings_file._check({"TT_PROVIDER_SECRET": "ab'cd"})


def test_system_status_carries_the_tastytrade_state(env, monkeypatch):
    """For the monitor token's pre-open check (on its list), from the cache only."""
    from app.main import app
    from app.broker import status as st2
    monkeypatch.setitem(st2._cache, "result",
                        "rejected: {'error_code': 'invalid_grant', 'error_description': "
                        "'Grant revoked'}")
    body = TestClient(app).get("/api/system/status").json()["tastytrade"]
    assert body["connected"] is False and body["conn_state"] == "disconnected"
    assert "grant was revoked" in body["reason"]
    monkeypatch.setitem(st2._cache, "result", "ok")
    assert TestClient(app).get("/api/system/status").json()["tastytrade"] == {
        "connected": True, "conn_state": "ready"}


def test_system_status_never_probes(env, monkeypatch):
    from app.main import app
    calls = []

    async def probe(force=False):
        calls.append(1)
    monkeypatch.setattr(st, "probe", probe)
    monkeypatch.setattr(st, "_do_probe", probe)
    TestClient(app).get("/api/system/status")
    assert calls == []



def test_system_status_says_not_checked_yet_before_the_first_probe(env, monkeypatch):
    from app.main import app
    from app.broker import status as st2
    monkeypatch.setitem(st2._cache, "result", None)
    monkeypatch.setitem(st2._cache, "at", 0.0)
    body = TestClient(app).get("/api/system/status").json()["tastytrade"]
    assert body["detail"] == "not checked yet" and body["reason"] == "not checked yet"


def test_the_dotenv_mute_is_removed_after_the_parse(env):
    import logging
    env.write_text("TT_PROVIDER_SECRET='a'b'\n")
    settings_file.unparsable_keys(st.TT_KEYS)
    assert not logging.getLogger("dotenv.main").filters
