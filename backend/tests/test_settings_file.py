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
    assert client.get("/health").json() == {"status": "ok", "trader": False,
                                            "settings_writable": False}
    body = client.get("/api/system/status").json()     # the reason: authenticated route
    assert body["settings_writable"] is False and "not the live service" in body["settings_reason"]


# --- the write --------------------------------------------------------------------
def test_write_upserts_lines(settings_writer):
    settings_writer.write_text("A=1\nENABLE_LIVE_ORDERS=false\n")
    settings_file.write_env({"ENABLE_LIVE_ORDERS": "true", "NEW": "x"})
    assert settings_writer.read_text() == "A=1\nENABLE_LIVE_ORDERS=true\nNEW=x\n"


@pytest.mark.parametrize("value", ["a\nENABLE_LIVE_ORDERS=true", "a\rENABLE_LIVE_ORDERS=true",
                                   "a\r\nENABLE_LIVE_ORDERS=true", "a\u2028B=1", "a\x00b",
                                   "a b", "a#b", "a'b", 'a"b', "é"])
def test_a_value_that_is_not_a_plain_token_is_refused(settings_writer, value):
    """dotenv splits lines on \r too: "tok\rENABLE_LIVE_ORDERS=true" would flip routing
    at the next restart. Nothing is written."""
    settings_writer.write_text("A=1\n")
    with pytest.raises(ValueError):
        settings_file.write_env({"TT_REFRESH_TOKEN": value})
    assert settings_writer.read_text() == "A=1\n"


@pytest.mark.parametrize("key", ["lower", "A-B", "A B", "A=B", "1A", ""])
def test_a_key_that_is_not_an_env_name_is_refused(settings_writer, key):
    with pytest.raises(ValueError):
        settings_file.write_env({key: "x"})


def test_real_token_shapes_are_accepted(settings_writer):
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abc-DEF_123+/="
    settings_file.write_env({"TT_REFRESH_TOKEN": token, "TT_PROVIDER_SECRET": "a1b2c3~x:y"})
    assert f"TT_REFRESH_TOKEN={token}\n" in settings_writer.read_text()


def test_tt_save_maps_a_bad_value_to_422_and_changes_nothing(settings_writer, monkeypatch):
    from app.auth import routes as auth_routes
    from app.main import app
    settings_writer.write_text("ENABLE_LIVE_ORDERS=false\n")
    monkeypatch.setattr(get_settings(), "tt_refresh_token", "old")
    monkeypatch.setattr(auth_routes, "reset_tt_session", lambda: pytest.fail("no reset"))
    r = TestClient(app).put("/api/auth/tastytrade",
                            json={"refresh_token": "tok\rENABLE_LIVE_ORDERS=true"})
    assert r.status_code == 422
    assert settings_writer.read_text() == "ENABLE_LIVE_ORDERS=false\n"
    assert get_settings().tt_refresh_token == "old"


def test_route_level_observer_gets_503_and_nothing_is_written(settings_writer, monkeypatch):
    from app.main import app
    settings_writer.write_text("ENABLE_LIVE_ORDERS=false\n")
    monkeypatch.setattr(trader_lock, "is_observer", lambda: True)
    client = TestClient(app)
    assert client.put("/api/system/live-orders", json={"enabled": True}).status_code == 503
    assert client.put("/api/auth/tastytrade", json={"refresh_token": "x"}).status_code == 503
    assert settings_writer.read_text() == "ENABLE_LIVE_ORDERS=false\n"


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
    monkeypatch.setattr(settings_file.sys, "platform", "linux")      # the hosted stack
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


# --- a save never loses the other settings ------------------------------------------
def test_a_lost_file_behind_the_live_symlink_is_not_replaced(tmp_path, monkeypatch):
    """The live tree's .env is a symlink to the repo's file. If that is gone, a save must
    not create a new one holding a single setting."""
    link = tmp_path / ".env"
    link.symlink_to(tmp_path / "gone.env")
    monkeypatch.setenv("APP_ENV_FILE", str(link))
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    with pytest.raises(settings_file.SettingsFileProblem, match="missing.*create an empty one"):
        settings_file.write_env({"ENABLE_LIVE_ORDERS": "true"})
    assert not (tmp_path / "gone.env").exists() and _leftovers(tmp_path) == []
    (tmp_path / "gone.env").touch(0o600)                # the advice works
    settings_file.write_env({"ENABLE_LIVE_ORDERS": "true"})
    assert (tmp_path / "gone.env").read_text() == "ENABLE_LIVE_ORDERS=true\n"


def test_a_file_that_vanished_since_the_last_save_is_not_recreated(settings_writer):
    settings_file.write_env({"A": "1"})                 # a first-time setup may create it
    settings_writer.unlink()
    with pytest.raises(settings_file.SettingsFileProblem, match="missing"):
        settings_file.write_env({"B": "2"})
    assert not settings_writer.exists()


def test_the_file_present_at_import_counts_as_seen(settings_writer):
    assert settings_file._known_file() == set()
    settings_writer.write_text("A=1\n")
    assert settings_file._known_file() == {os.path.realpath(settings_writer)}


@pytest.mark.parametrize("url, body", [
    ("/api/auth/tastytrade", {"refresh_token": "newtoken"}),
    ("/api/system/live-orders", {"enabled": True})])
def test_the_routes_say_the_file_is_missing_and_change_nothing(settings_writer, monkeypatch,
                                                               url, body):
    from app.auth import routes as auth_routes
    from app.main import app
    from app.routers import system
    monkeypatch.setattr(auth_routes, "reset_tt_session", lambda: pytest.fail("no reset"))

    async def none_open():
        return 0
    monkeypatch.setattr(system, "_open_trade_count", none_open)
    monkeypatch.setattr(get_settings(), "tt_refresh_token", "old")
    monkeypatch.setattr(settings_file, "_seen", {os.path.realpath(settings_writer)})
    r = TestClient(app).put(url, json=body)
    assert r.status_code == 409 and "missing" in r.json()["detail"]
    assert "newtoken" not in r.text and not settings_writer.exists()
    assert get_settings().tt_refresh_token == "old"
    assert get_settings().enable_live_orders is False


def test_every_other_byte_is_kept(settings_writer):
    old = (b"\xef\xbb\xbf# caf\xc3\xa9 \xff\r\n\r\nA = 'q w' # note\r\n"
           b"export TT_REFRESH_TOKEN=old\r\n  B=2  \n\nLAST=x")
    settings_writer.write_bytes(old)
    settings_file.write_env({"TT_REFRESH_TOKEN": "new"})
    assert settings_writer.read_bytes() == old.replace(b"TOKEN=old", b"TOKEN=new")
    settings_file.write_env({"ADDED": "1"})
    assert settings_writer.read_bytes() == (
        old.replace(b"TOKEN=old", b"TOKEN=new") + b"\r\nADDED=1\r\n")


def test_a_repeated_key_is_saved_where_the_reader_looks(settings_writer):
    """dotenv keeps the last line of a repeated key: changing the first saved nothing."""
    from dotenv import dotenv_values
    settings_writer.write_text("A=first\nB=1\nA=second\n")
    settings_file.write_env({"A": "new"})
    assert settings_writer.read_text() == "A=first\nB=1\nA=new\n"
    assert dotenv_values(settings_writer)["A"] == "new"


def test_a_similar_key_or_a_comment_is_not_the_key(settings_writer):
    settings_writer.write_text("#A=0\nXA=1\nA_B=2\n")
    settings_file.write_env({"A": "new"})
    assert settings_writer.read_text() == "#A=0\nXA=1\nA_B=2\nA=new\n"


def test_an_edit_made_during_the_save_is_not_overwritten(settings_writer, monkeypatch):
    settings_writer.write_text("A=1\n")
    real = os.chmod

    def someone_edits(path, mode):
        settings_writer.write_text("A=1\nEDITED=yes\n")
        real(path, mode)
    monkeypatch.setattr(os, "chmod", someone_edits)
    with pytest.raises(settings_file.SettingsFileProblem, match="changed"):
        settings_file.write_env({"A": "2"})
    assert settings_writer.read_text() == "A=1\nEDITED=yes\n"
    assert _leftovers(settings_writer.parent) == []


def test_a_failed_in_place_write_puts_the_old_file_back(settings_writer, monkeypatch):
    settings_writer.write_text("A=1\nTT_REFRESH_TOKEN=keep\n")
    monkeypatch.setattr(os.path, "ismount", lambda p: True)
    monkeypatch.setattr(settings_file.sys, "platform", "linux")      # the hosted stack
    real, calls = os.fsync, []

    def full_disk(fd):
        calls.append(fd)
        if len(calls) == 2:                         # 1: the temp file, 2: the in-place write
            raise OSError(errno.ENOSPC, "no space")
        real(fd)
    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError):
        settings_file.write_env({"A": "a-much-longer-value"})
    assert settings_writer.read_text() == "A=1\nTT_REFRESH_TOKEN=keep\n"
    assert _leftovers(settings_writer.parent) == []


@pytest.mark.parametrize("code", [errno.EBUSY, errno.EXDEV])
def test_the_mac_never_writes_in_place(settings_writer, monkeypatch, code):
    settings_writer.write_text("A=1\n")
    monkeypatch.setattr(settings_file.sys, "platform", "darwin")
    monkeypatch.setattr(settings_file, "_write_in_place",
                        lambda *a: pytest.fail("a non-atomic write"))

    def refuse(src, dst):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        settings_file.write_env({"A": "2"})
    monkeypatch.setattr(os.path, "ismount", lambda p: True)
    with pytest.raises(OSError):
        settings_file.write_env({"A": "2"})
    assert settings_writer.read_text() == "A=1\n" and _leftovers(settings_writer.parent) == []


def test_a_save_waits_briefly_for_the_lock_then_refuses(settings_writer, monkeypatch):
    import fcntl
    settings_writer.write_text("A=1\n")
    monkeypatch.setattr(settings_file, "_LOCK_WAIT", 0.05)
    lock = settings_writer.parent / settings_file.LOCK_NAME
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(settings_file.SettingsFileProblem, match="another program"):
            settings_file.write_env({"A": "2"})
        assert settings_writer.read_text() == "A=1\n"
    settings_file.write_env({"A": "2"})                 # released
    assert settings_writer.read_text() == "A=2\n"
    assert settings_file._LOCK_WAIT <= 0.5              # it runs on the event loop


def test_old_leftover_copies_are_removed_and_nothing_else(settings_writer, monkeypatch):
    folder = settings_writer.parent
    names = {"old": ".env.tswrite.abcd1234.tmp", "fresh": ".env.tswrite.zzzz9999.tmp",
             "backup": ".env.live", "other": ".env.original.tmp", "date": ".env.20261226.tmp"}
    for n in names.values():
        (folder / n).write_text("X=1\n")
        if n != names["fresh"]:
            os.utime(folder / n, (1, 1))
    (folder / ".env.tswrite.linked01.tmp").symlink_to(folder / names["backup"])
    assert settings_file.clean_leftovers() == 1
    assert not (folder / names["old"]).exists()
    assert all((folder / names[k]).exists() for k in ("fresh", "backup", "other", "date"))
    assert (folder / ".env.tswrite.linked01.tmp").is_symlink()
    monkeypatch.delenv("TS_LIVE_SERVICE")               # not the live service: hands off
    os.utime(folder / names["fresh"], (1, 1))
    assert settings_file.clean_leftovers() == 0 and (folder / names["fresh"]).exists()


def test_the_writers_temp_name_is_one_the_cleanup_and_git_know(settings_writer, monkeypatch):
    import subprocess
    seen, real = [], os.replace

    def note(src, dst):
        seen.append(os.path.basename(src))
        real(src, dst)
    monkeypatch.setattr(os, "replace", note)
    settings_file.write_env({"A": "1"})
    assert settings_file._TMP_NAME.fullmatch(seen[0])
    if (BACKEND.parent / ".git").exists():
        for name in (seen[0], settings_file.LOCK_NAME):
            r = subprocess.run(["git", "check-ignore", "-q", f"backend/{name}"],
                               cwd=BACKEND.parent)
            assert r.returncode == 0, name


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
    """Settings.model_config's env_file is config._settings_path() at import; the writer
    calls env_path() per save. They only diverge if APP_ENV_FILE changes after import,
    which only tests do."""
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


_READ_FLAGS = {"O_RDONLY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK"}


def _read_only_flags(arg, os_names) -> bool:
    """An os.open flags expression provably read-only: only ``os.O_RDONLY`` and the
    allow-listed read flags, joined by ``|``, O_RDONLY required. Any other name, any
    int literal, getattr, a variable or a call is not provable."""
    import ast
    seen = set()

    def ok(node) -> bool:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return ok(node.left) and ok(node.right)
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in os_names and node.attr in _READ_FLAGS):
            seen.add(node.attr)
            return True
        return False
    return arg is not None and ok(arg) and "O_RDONLY" in seen


def _file_writes(tree) -> list[int]:
    """Lines that write files: write_text/write_bytes, os.replace/os.rename, os.open
    unless provably read-only, and open()/io.open()/os.fdopen() in a write mode (an
    unknown mode counts as a write). ``import os as x`` and ``from os import open`` are
    followed."""
    import ast
    os_names, from_os = {"os"}, {}              # from os import open as oo -> {"oo": "open"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            os_names |= {a.asname or a.name for a in node.names if a.name == "os"}
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            from_os.update({a.asname or a.name: a.name for a in node.names
                            if a.name in ("open", "replace", "rename")})
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node.func._called = True
    lines = []
    writers = {"open", "replace", "rename", "truncate", "link", "symlink", "ftruncate"}
    for node in ast.walk(tree):
        # A reference to an os writer that isn't a direct call (f = os.open; getattr(os,
        # "open")) can't be followed: conservatively a write.
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in os_names and node.attr in writers):
            parent_call = getattr(node, "_called", False)
            if not parent_call:
                lines.append(node.lineno)
        if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr"
                and len(node.args) >= 2 and isinstance(node.args[0], ast.Name)
                and node.args[0].id in os_names and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in writers):
            lines.append(node.lineno)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_attr = isinstance(fn, ast.Attribute)
        name = fn.attr if is_attr else getattr(fn, "id", "")
        owner = getattr(fn.value, "id", "") if is_attr else ""
        on_os = is_attr and owner in os_names
        bare_os = not is_attr and name in from_os              # from os import open
        if bare_os:
            name = from_os[name]
        if name in ("write_text", "write_bytes"):
            lines.append(node.lineno)
        elif owner == "shutil" and name in ("copy", "copy2", "copyfile", "copyfileobj",
                                             "copytree", "move"):
            lines.append(node.lineno)
        elif on_os and name in ("truncate", "ftruncate", "link", "symlink"):
            lines.append(node.lineno)
        elif owner == "io" and name == "FileIO":
            mode = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg == "mode"), None)
            if mode is not None and not (isinstance(mode, ast.Constant)
                                         and mode.value in ("r", "rb")):
                lines.append(node.lineno)
        elif name in ("replace", "rename") and (on_os or bare_os
                                                or (is_attr and len(node.args) == 1)):
            lines.append(node.lineno)            # os.replace(a, b) / Path.replace(b)
        elif name == "open" and (on_os or bare_os):
            flags = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg == "flags"), None)
            if not _read_only_flags(flags, os_names):
                lines.append(node.lineno)
        elif name in ("open", "fdopen"):
            # open(path, mode) / io.open / os.fdopen(fd, mode); Path.open(mode) has it first.
            path_open = is_attr and name == "open" and owner not in ("io", "codecs")
            pos = 0 if path_open else 1
            mode = node.args[pos] if len(node.args) > pos else next(
                (k.value for k in node.keywords if k.arg == "mode"), None)
            if mode is None:
                continue                         # the default mode is read
            if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)) or \
                    any(ch in mode.value for ch in "wax+"):
                lines.append(node.lineno)
    return lines


def test_only_settings_file_can_write_the_settings_file():
    """No module but settings_file.py writes a path built from ``.env`` / env_path, and
    the pre-ADR writer (_upsert_env) is gone. AST-based: a file-write call anywhere in a
    module whose code holds a ``.env`` path string or calls env_path() is flagged."""
    import ast
    offenders = []
    for path in APP.rglob("*.py"):
        text = path.read_text()
        if path.name == "settings_file.py":
            continue
        assert "TS_LIVE_SERVICE" not in text, path
        assert "_upsert_env" not in text, path
        tree = ast.parse(text)
        names_env = any(
            (isinstance(n, ast.Constant) and isinstance(n.value, str)
             and re.fullmatch(r"(.*/)?\.env(\.[\w-]+)?", n.value))
            or (isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == "env_path")
            for n in ast.walk(tree))
        if names_env and _file_writes(tree):
            offenders.append(str(path.relative_to(BACKEND)))
    assert offenders == []


@pytest.mark.parametrize("code, writes", [
    ("fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n", False),
    ("fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)\n", True),
    ("fd = os.open(path, flags)\n", True),
    ("fd = os.open(path, os.O_RDONLY | 1)\n", True),
    ("fd = os.open(path, os.O_RDONLY | getattr(os, 'O_WRONLY'))\n", True),
    ("W = os.O_WRONLY | os.O_CREAT\nfd = os.open(path, W)\n", True),
    ("fd = os.open(path, os.O_RDONLY | 0o1101)\n", True),
    ("fd = os.open(path, os.O_NOFOLLOW)\n", True),               # O_RDONLY required
    ("import os as o\nfd = o.open(path, o.O_WRONLY)\n", True),
    ("from os import open as oo\nfd = oo(path, 1)\n", True),
    ("import io\nio.open(path, 'w')\n", True),
    ("open(path, mode_var)\n", True),
    ("open(path)\n", False),
    ("open(path, 'r')\n", False),
    ("import os as o\nfd = o.open('/x/.env', o.O_WRONLY)\n", True),          # M13, literal path
    ("import io\nio.open('/x/.env', 'w')\n", True),                          # M16
    ("f = os.open\nf(path, 1)\n", True),
    ("fn = getattr(os, 'open')\n", True),
    ("import shutil\nshutil.copyfile(a, b)\n", True),
    ("import shutil\nshutil.move(a, b)\n", True),
    ("os.truncate(path, 0)\n", True),
    ("os.link(a, b)\n", True),
    ("import io\nio.FileIO(path, 'w')\n", True),
    ("import io\nio.FileIO(path)\n", False),
])
def test_the_writer_scan_tells_a_read_only_open_from_a_write(code, writes):
    import ast
    assert bool(_file_writes(ast.parse(code))) is writes


def test_the_writer_scan_would_have_caught_the_old_writer():
    import ast
    old = ('_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"\n'
           "def _upsert_env(path, values):\n"
           "    path.write_text('x')\n")
    assert _file_writes(ast.parse(old)) == [3]
    path_style = ("p.open('w')\n"
                  "tmp.replace(target)\n"
                  "Path(t).rename(x)\n"
                  "os.open(p, os.O_WRONLY)\n"
                  "s = 'a'.replace('a', 'b')\n"
                  "open(p)\n")
    assert _file_writes(ast.parse(path_style)) == [1, 2, 3, 4]


# --- phase 2a ----------------------------------------------------------------------
def test_default_database_is_never_trading_db():
    assert "trading.db" not in Settings.model_fields["database_url"].default
    assert Settings.model_fields["database_url"].default.endswith("dev.db")


def test_dead_session_store_settings_are_gone():
    assert "persist_session" not in Settings.model_fields
    assert "session_store_path" not in Settings.model_fields


def test_the_module_scan_flags_a_writer_that_names_env():
    import ast
    src = ('P = Path(__file__).parent / ".env"\n'
           "def save():\n"
           "    P.write_text('x')\n")
    tree = ast.parse(src)
    assert any(isinstance(n, ast.Constant) and n.value == ".env" for n in ast.walk(tree))
    assert _file_writes(tree) == [3]
