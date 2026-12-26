"""scripts/clean_env.py (the user runs it on the real backend/.env): it removes only the
agreed settings, keeps every other byte, prints no value and can undo itself. Every file
here is made up; the backups folder is a temp one."""
from __future__ import annotations

import fcntl
import importlib.util
import os
import stat
from pathlib import Path

import pytest

from app import settings_file
from app.config import Settings

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "clean_env.py"
ENV = (b"# --- App ---\r\n"
       b"APP_SECRET_KEY=sentinel-secret\r\n"
       b"\r\n"
       b"# caf\xc3\xa9 \xff which hosts, sentinel-note\n"
       b"ALLOWED_HOSTS=sentinel.example\n"
       b"ENVIRONMENT=sentinel-env\n"
       b"CORS_ORIGINS='http://sentinel' # keep\n"
       b"\n"
       b"# engine, sentinel-note\n"
       b"# TRADE_STREAM_SHADOW=false\n"
       b"MAX_STRATEGIES=5\n"
       b"export SCAN_INTERVAL_SECONDS = 60\n"
       b"\n"
       b"TT_ACCOUNT_NUMBER=\"sentinel-acct\"\n"
       b"TT_REFRESH_TOKEN=sentinel-token\n"
       b"TRADE_STREAM_SHADOW=true\n"
       b"# back-fill, sentinel-note\n"
       b"XSP_FLY_SETTLEMENT_TRUEUP_SINCE=2026-12-17\n"
       b"ENABLE_LIVE_ORDERS=true")
CLEAN = (b"\r\n"
         b"# caf\xc3\xa9 \xff which hosts, sentinel-note\n"
         b"ALLOWED_HOSTS=sentinel.example\n"
         b"CORS_ORIGINS='http://sentinel' # keep\n"
         b"\n"
         b"# TRADE_STREAM_SHADOW=false\n"
         b"\n"
         b"TT_REFRESH_TOKEN=sentinel-token\n"
         b"TRADE_STREAM_SHADOW=true\n"
         b"# back-fill, sentinel-note\n"             # may describe the next setting too
         b"ENABLE_LIVE_ORDERS=true")


@pytest.fixture
def mod(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("clean_env", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "BACKUPS", tmp_path / "backups")
    monkeypatch.setattr(m, "LOCK_WAIT", 0.05)
    return m


@pytest.fixture
def env(tmp_path):
    folder = tmp_path / "backend"
    folder.mkdir()
    path = folder / ".env"
    path.write_bytes(ENV)
    path.chmod(0o600)
    return path


def _run(mod, capsys, *argv, code=0):
    assert mod.main([str(a) for a in argv]) == code
    out = "".join(capsys.readouterr())
    assert "sentinel" not in out and "2026-12-17" not in out          # never a value
    return out


def _backups(mod):
    return sorted(mod.BACKUPS.glob("*")) if mod.BACKUPS.exists() else []


def test_check_changes_nothing_and_names_what_would_go(mod, env, capsys):
    out = _run(mod, capsys, "check", env)
    assert env.read_bytes() == ENV and _backups(mod) == []
    assert [p.name for p in env.parent.iterdir()] == [".env"]
    for name in mod.NAMES:
        assert f"{name}: would be removed" in out
    assert "Comment lines that would go with them: 2" in out
    assert "that stay, because another setting follows: 2" in out
    assert "placeholder cards: no" in out
    stays = out.split("Settings that stay: ")[1]
    assert "ALLOWED_HOSTS" in stays and "CORS_ORIGINS" in stays and "TRADE_STREAM_SHADOW" in stays


def test_apply_removes_only_the_agreed_lines(mod, env, capsys):
    env.chmod(0o644)
    _run(mod, capsys, "apply", env)
    assert env.read_bytes() == CLEAN
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    backup, = _backups(mod)
    assert backup.read_bytes() == ENV and stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert sorted(p.name for p in env.parent.iterdir()) == [".env", ".env.lock"]


def test_apply_twice_does_nothing_the_second_time(mod, env, capsys):
    _run(mod, capsys, "apply", env)
    before = env.stat().st_mtime_ns
    assert "Already clean" in _run(mod, capsys, "apply", env)
    assert env.stat().st_mtime_ns == before and len(_backups(mod)) == 1


def test_undo_restores_the_file_exactly_and_twice_is_safe(mod, env, capsys):
    _run(mod, capsys, "apply", env)
    _run(mod, capsys, "undo", env)
    assert env.read_bytes() == ENV
    assert "Nothing to put back" in _run(mod, capsys, "undo", env)
    assert env.read_bytes() == ENV


def test_undo_keeps_what_was_saved_since(mod, env, capsys, monkeypatch):
    """The app saves a new token (through its own writer) after the clean-up."""
    _run(mod, capsys, "apply", env)
    monkeypatch.setenv("APP_ENV_FILE", str(env))
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    settings_file.write_env({"TT_REFRESH_TOKEN": "newer", "ADDED": "1"})
    _run(mod, capsys, "undo", env)
    assert env.read_bytes() == ENV.replace(b"=sentinel-token", b"=newer") + b"\r\nADDED=1\r\n"


def test_undo_does_not_duplicate_a_setting_that_is_back(mod, env, capsys):
    _run(mod, capsys, "apply", env)
    env.write_bytes(env.read_bytes() + b"\nMAX_STRATEGIES=7\n")
    out = _run(mod, capsys, "undo", env)
    text = env.read_bytes()
    assert "MAX_STRATEGIES" not in out and "SCAN_INTERVAL_SECONDS" in out
    assert text.count(b"MAX_STRATEGIES") == 1 and b"MAX_STRATEGIES=7" in text
    assert text.count(b"# engine") == 1 and text.count(b"SCAN_INTERVAL_SECONDS") == 1
    _run(mod, capsys, "apply", env)                       # now MAX_STRATEGIES=7 too
    env.write_bytes(env.read_bytes() + b"MAX_STRATEGIES=7\nSCAN_INTERVAL_SECONDS=1\n")
    _run(mod, capsys, "undo", env)
    assert b"# engine" not in env.read_bytes()            # its whole group is back already


def test_undo_without_a_backup_stops(mod, env, capsys):
    assert "nothing to undo" in _run(mod, capsys, "undo", env, code=1)
    assert env.read_bytes() == ENV


@pytest.mark.parametrize("value, want", [
    ("5", "no"), ("'5' ", "no"), ("5 # note", "no"), ("2", "yes"), ("9", "yes"),
    ("x", "can't tell")])
def test_the_placeholder_answer_matches_the_registry(mod, env, capsys, value, want):
    assert mod.DEFAULT_MAX_STRATEGIES == Settings.model_fields["max_strategies"].default
    env.write_text(f"MAX_STRATEGIES={value}\n")
    assert f"placeholder cards: {want}" in _run(mod, capsys, "check", env)


@pytest.mark.parametrize("command", ["check", "apply", "undo"])
def test_a_link_another_name_or_a_missing_file_is_refused(mod, env, tmp_path, capsys, command):
    live = tmp_path / "live"
    live.mkdir()
    (live / ".env").symlink_to(env)                       # the live tree's layout
    keys = env.parent / ".env.live"
    keys.write_text("APCA_LIVE_API_KEY_ID=sentinel\n")
    if command == "undo":
        _run(mod, capsys, "apply", env)
    before = env.read_bytes()
    for path in (live / ".env", keys, tmp_path / ".env", env.parent):
        assert "Stopped" in _run(mod, capsys, command, path, code=1)
    assert env.read_bytes() == before and keys.read_text().endswith("sentinel\n")
    assert (live / ".env").is_symlink()


def test_a_hard_link_or_another_owner_is_refused(mod, env, capsys, monkeypatch):
    other = env.parent / "copy"
    os.link(env, other)
    assert "hard link" in _run(mod, capsys, "apply", env, code=1)
    other.unlink()
    monkeypatch.setattr(mod.os, "getuid", lambda: os.stat(env).st_uid + 1)
    assert "another user" in _run(mod, capsys, "apply", env, code=1)
    assert env.read_bytes() == ENV and _backups(mod) == []


def test_undo_never_uses_another_files_backup(mod, env, tmp_path, capsys):
    other = tmp_path / "other" / ".env"
    other.parent.mkdir()
    other.write_bytes(b"A=1\n")
    _run(mod, capsys, "apply", env)
    assert "nothing to undo" in _run(mod, capsys, "undo", other, code=1)
    assert other.read_bytes() == b"A=1\n"
    _run(mod, capsys, "undo", env)
    assert env.read_bytes() == ENV


@pytest.mark.parametrize("text", [
    b"ENVIRONMENT=x\nNOTE='sentinel one\nMAX_STRATEGIES=5\ntwo'\n",
    b'NOTE="sentinel\\"\nMAX_STRATEGIES=5\n"\n'])
def test_a_multi_line_value_is_refused(mod, env, capsys, text):
    env.write_bytes(text)
    assert "NOTE" in _run(mod, capsys, "apply", env, code=1)
    assert env.read_bytes() == text and _backups(mod) == []


def test_it_waits_for_the_apps_lock_then_stops(mod, env, capsys):
    assert mod.LOCK_NAME == settings_file.LOCK_NAME
    assert mod.TMP_PREFIX == settings_file._TMP_PREFIX
    with open(env.parent / settings_file.LOCK_NAME, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert "saving a setting" in _run(mod, capsys, "apply", env, code=1)
    assert env.read_bytes() == ENV


def test_an_edit_during_apply_is_not_overwritten(mod, env, capsys, monkeypatch):
    real = mod._backup

    def edited(source, data):
        env.write_bytes(ENV + b"\nEDITED=1\n")
        return real(source, data)
    monkeypatch.setattr(mod, "_backup", edited)
    assert "changed while" in _run(mod, capsys, "apply", env, code=1)
    assert env.read_bytes() == ENV + b"\nEDITED=1\n"
    assert not [p for p in env.parent.iterdir() if p.name.endswith(".tmp")]


def test_a_failed_backup_leaves_the_file_alone(mod, env, tmp_path, capsys):
    (tmp_path / "backups").write_text("not a folder")
    assert "Stopped" in _run(mod, capsys, "apply", env, code=1)
    assert env.read_bytes() == ENV


def test_it_uses_only_the_standard_library():
    import ast
    import sys
    tops = {(n.module or "").split(".")[0] if isinstance(n, ast.ImportFrom) else
            n.names[0].name.split(".")[0]
            for n in ast.walk(ast.parse(SCRIPT.read_text()))
            if isinstance(n, (ast.Import, ast.ImportFrom))}
    assert tops <= set(sys.stdlib_module_names)
