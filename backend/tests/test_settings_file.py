"""ADR-0008 phase 1 + 2a: only the live service writes the settings file.

The process environment's TS_LIVE_SERVICE=1 (never a line in .env) and not being an
observer allow writes; APP_ENV_FILE picks the file for reader and writer alike; the
write is atomic through a symlink, or in place on a bind-mounted single file."""
from __future__ import annotations

import errno
import os
import re
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, settings_file
from app.config import Settings, get_settings
from app.engine import trader_lock

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"


def _leftovers(directory: Path) -> list[str]:
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


# --- the gate ---------------------------------------------------------------------
def test_without_the_flag_both_routes_refuse_and_change_nothing(tmp_path, monkeypatch):
    from app.auth import routes as auth_routes
    from app.main import app
    env = tmp_path / "settings.env"
    env.write_text("ENABLE_LIVE_ORDERS=false\nTT_PROVIDER_SECRET=old\n")
    before = env.read_bytes()
    monkeypatch.setenv("APP_ENV_FILE", str(env))
    monkeypatch.setattr(get_settings(), "tt_provider_secret", "old")
    monkeypatch.setattr(auth_routes, "reset_tt_session", lambda: pytest.fail("no reset"))
    client = TestClient(app)

    r = client.put("/api/auth/tastytrade", json={"provider_secret": "new", "refresh_token": "x"})
    assert r.status_code == 409 and "read-only" in r.json()["detail"]
    r = client.put("/api/system/live-orders", json={"enabled": True})
    assert r.status_code == 409 and "read-only" in r.json()["detail"]

    assert env.read_bytes() == before
    assert get_settings().tt_provider_secret == "old"
    assert get_settings().enable_live_orders is False


def test_observer_may_never_write_even_with_the_flag(settings_writer, monkeypatch):
    monkeypatch.setattr(trader_lock, "is_observer", lambda: True)
    ok, why = settings_file.writes_allowed()
    assert not ok and "observer" in why
    with pytest.raises(settings_file.SettingsReadOnly):
        settings_file.write_env({"ENABLE_LIVE_ORDERS": "true"})
    assert not settings_writer.exists()


def test_the_flag_in_the_settings_file_is_ignored(tmp_path, monkeypatch):
    env = tmp_path / "settings.env"
    env.write_text("TS_LIVE_SERVICE=1\n")
    monkeypatch.setenv("APP_ENV_FILE", str(env))
    assert settings_file.writes_allowed()[0] is False
    assert "ts_live_service" not in Settings.model_fields
    with pytest.raises(settings_file.SettingsReadOnly):
        settings_file.write_env({"X": "1"})


def test_empty_app_env_file_means_no_file_and_no_writes(monkeypatch):
    monkeypatch.setenv("APP_ENV_FILE", "")
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    assert settings_file.env_path() is None
    assert settings_file.writes_allowed() == (False, "no settings file (APP_ENV_FILE is empty)")


def test_health_reports_whether_settings_are_writable(monkeypatch, settings_writer):
    from app.main import app
    client = TestClient(app)
    assert client.get("/health").json()["settings_writable"] is True
    monkeypatch.delenv("TS_LIVE_SERVICE")
    body = client.get("/health").json()
    assert body["settings_writable"] is False and "not the live service" in body["settings_reason"]


# --- the write --------------------------------------------------------------------
def test_write_upserts_lines(settings_writer):
    settings_writer.write_text("A=1\nENABLE_LIVE_ORDERS=false\n")
    settings_file.write_env({"ENABLE_LIVE_ORDERS": "true", "NEW": "x"})
    assert settings_writer.read_text() == "A=1\nENABLE_LIVE_ORDERS=true\nNEW=x\n"


def test_a_value_with_a_newline_is_refused(settings_writer):
    with pytest.raises(ValueError):
        settings_file.write_env({"TT_REFRESH_TOKEN": "a\nENABLE_LIVE_ORDERS=true"})


def test_write_goes_through_a_symlink_keeping_it_and_the_mode(tmp_path, monkeypatch):
    real = tmp_path / "real" / ".env"
    real.parent.mkdir()
    real.write_text("A=1\n")
    os.chmod(real, 0o600)
    link_dir = tmp_path / "live"
    link_dir.mkdir()
    link = link_dir / ".env"
    link.symlink_to(real)
    monkeypatch.setenv("APP_ENV_FILE", str(link))
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")

    settings_file.write_env({"ENABLE_LIVE_ORDERS": "true"})

    assert link.is_symlink() and os.path.realpath(link) == str(real.resolve())
    assert real.read_text() == "A=1\nENABLE_LIVE_ORDERS=true\n"
    assert stat.S_IMODE(os.stat(real).st_mode) == 0o600
    assert _leftovers(real.parent) == [] and _leftovers(link_dir) == []


def test_a_new_settings_file_is_created_0600(settings_writer):
    settings_file.write_env({"A": "1"})
    assert stat.S_IMODE(os.stat(settings_writer).st_mode) == 0o600


@pytest.mark.parametrize("how", ["ebusy", "exdev", "ismount"])
def test_bind_mounted_file_is_rewritten_in_place(settings_writer, monkeypatch, how):
    settings_writer.write_text("A=1\nLONG_LINE=" + "x" * 200 + "\n")
    os.chmod(settings_writer, 0o640)
    inode = os.stat(settings_writer).st_ino
    if how == "ismount":
        real_ismount = os.path.ismount
        monkeypatch.setattr(os.path, "ismount",
                            lambda p: p == os.path.realpath(settings_writer) or real_ismount(p))
    else:
        code = errno.EBUSY if how == "ebusy" else errno.EXDEV

        def refuse(src, dst):
            raise OSError(code, os.strerror(code))
        monkeypatch.setattr(os, "replace", refuse)

    settings_file.write_env({"LONG_LINE": "short"})

    assert settings_writer.read_text() == "A=1\nLONG_LINE=short\n"     # truncated
    st = os.stat(settings_writer)
    assert st.st_ino == inode and stat.S_IMODE(st.st_mode) == 0o640
    assert _leftovers(settings_writer.parent) == []


def test_another_replace_error_is_raised_and_leaves_no_temp(settings_writer, monkeypatch):
    settings_writer.write_text("A=1\n")

    def refuse(src, dst):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        settings_file.write_env({"A": "2"})
    assert settings_writer.read_text() == "A=1\n"
    assert _leftovers(settings_writer.parent) == []


# --- one path, one writer ----------------------------------------------------------
@pytest.mark.parametrize("cwd", ["repo", "/"])
def test_relative_app_env_file_resolves_against_backend(monkeypatch, cwd):
    monkeypatch.chdir(BACKEND.parent if cwd == "repo" else "/")
    monkeypatch.setenv("APP_ENV_FILE", ".env.preview")
    assert settings_file.env_path() == BACKEND / ".env.preview"


def test_absolute_app_env_file_is_used_as_given(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV_FILE", str(tmp_path / "x.env"))
    assert settings_file.env_path() == tmp_path / "x.env"


@pytest.mark.parametrize("value", [None, ".env.preview", ""])
def test_reader_and_writer_resolve_the_same_path(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("APP_ENV_FILE", raising=False)
        assert settings_file.env_path() == BACKEND / ".env"
    else:
        monkeypatch.setenv("APP_ENV_FILE", value)
    path = settings_file.env_path()
    assert config._settings_path() == (str(path) if path else None)


def test_the_test_run_loaded_no_settings_file():
    """tests/__init__ set APP_ENV_FILE="" before the app was imported."""
    assert Settings.model_config["env_file"] is None


def test_there_is_exactly_one_settings_writer():
    writers = []
    for path in APP.rglob("*.py"):
        if path.name == "settings_file.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"\.env\b", line) and re.search(r"write_text|os\.replace|open\(|\.write\(", line):
                writers.append(f"{path.relative_to(BACKEND)}:{n}")
        assert "TS_LIVE_SERVICE" not in path.read_text(), path
    assert writers == []


# --- phase 2a ----------------------------------------------------------------------
def test_default_database_is_never_trading_db():
    assert "trading.db" not in Settings.model_fields["database_url"].default
    assert Settings.model_fields["database_url"].default.endswith("dev.db")


def test_dead_session_store_settings_are_gone():
    assert "persist_session" not in Settings.model_fields
    assert "session_store_path" not in Settings.model_fields
