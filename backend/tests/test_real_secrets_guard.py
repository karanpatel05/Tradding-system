"""Nothing but the user's own scripts changes the real password or tokens, with or without conftest.py.

A guard that fails must not do harm here: "the real folder" is a made-up one in every test that could
write. The real path itself is only compared, never written."""
from __future__ import annotations

import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

from app.auth import session as auth

BACKEND = Path(__file__).resolve().parents[1]
WORD = "made up for this test"


@pytest.fixture
def real(monkeypatch, tmp_path):
    """A made-up "real" folder with a password and a token in it."""
    folder = tmp_path / "Real Secrets"
    folder.mkdir()
    (folder / auth.PASSWORD_FILE).write_text("the user's own")
    (folder / auth.MONITOR_TOKEN_FILE).write_text("the user's token")
    monkeypatch.setattr(auth, "_real_dir", lambda: folder)
    monkeypatch.setattr(auth, "_users_script", False)
    monkeypatch.setenv("TS_SECRETS_DIR", str(folder))
    yield folder
    assert (folder / auth.PASSWORD_FILE).read_text() == "the user's own"
    assert (folder / auth.MONITOR_TOKEN_FILE).read_text() == "the user's token"
    assert sorted(p.name for p in folder.iterdir()) == sorted([auth.PASSWORD_FILE, auth.MONITOR_TOKEN_FILE])


WRITES = {"set": lambda: auth.set_password(WORD), "clear": lambda: auth.clear_password(),
          "token": lambda: auth.install_token(auth.MONITOR_TOKEN_FILE, rotate=True),
          "any file": lambda: auth.write_private(auth.secrets_dir() / "deeper" / "x", b"x")}


@pytest.mark.parametrize("what", WRITES)
@pytest.mark.parametrize("script", [False, True])
@pytest.mark.parametrize("live", [False, True])
def test_a_test_never_changes_the_real_files(real, monkeypatch, what, script, live):
    """Not even when it calls the user's script, or passes for the live service."""
    if script:
        auth.this_is_the_users_script()
    if live:
        monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    with pytest.raises(auth.RealSecretsRefused, match="Nothing was changed"):
        WRITES[what]()


def test_a_link_or_other_letter_case_is_the_same_folder(real, monkeypatch, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(real)
    for name in (str(link), str(real).upper() if Path(str(real).upper()).exists() else str(link)):
        monkeypatch.setenv("TS_SECRETS_DIR", name)
        with pytest.raises(auth.RealSecretsRefused):
            auth.set_password(WORD)


def test_a_scratch_folder_is_free(real, monkeypatch, tmp_path):
    monkeypatch.setenv("TS_SECRETS_DIR", str(tmp_path / "scratch"))
    auth.set_password(WORD)
    assert auth.password_state() == "set" and auth.clear_password()


def test_the_real_folder_is_the_users_whatever_the_environment_says(monkeypatch, tmp_path):
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TS_SECRETS_DIR", str(tmp_path / "x"))
    assert auth._real_dir() == home / "Library" / "Application Support" / "TradingSystem"
    assert not auth._is_real(auth.secrets_dir())
    with pytest.raises(auth.RealSecretsRefused):                    # only asks; it can't write
        auth._refuse_strangers(auth._real_dir() / auth.PASSWORD_FILE)


def _run(code: str, tmp_path: Path, *args: str, **env) -> subprocess.CompletedProcess:
    """A process of its own that takes ``tmp_path/real`` for the user's folder."""
    head = ("import pathlib\nfrom app.auth import session as auth\n"
            f"auth._real_dir = lambda: pathlib.Path({str(tmp_path / 'real')!r})\n")
    file = tmp_path / "test_code.py"
    file.write_text(head + code)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST") and k != "TS_LIVE_SERVICE"}
    return subprocess.run([sys.executable, *args, str(file)], cwd=BACKEND, capture_output=True, text=True, timeout=60,
                          env={**clean, "PYTHONPATH": str(BACKEND), "TS_SECRETS_DIR": str(tmp_path / "real"),
                               "APP_ENV_FILE": "", **env})


def test_without_conftest_it_is_refused_too(tmp_path):
    """What happened on 2026-12-27."""
    out = _run(f"def test_x():\n    auth.set_password({WORD!r})\n", tmp_path, "-m", "pytest", "-q",
               "--noconftest", "-p", "no:cacheprovider")
    assert out.returncode == 1 and "RealSecretsRefused" in out.stdout, out.stdout + out.stderr
    assert not (tmp_path / "real").exists()


@pytest.mark.parametrize("live", ["", "1"])
def test_any_other_code_is_refused_too(tmp_path, live):
    out = _run(f"auth.set_password({WORD!r})\n", tmp_path, TS_LIVE_SERVICE=live)
    assert out.returncode == 1 and "RealSecretsRefused" in out.stderr and not (tmp_path / "real").exists()


SCRIPTS = ("import getpass, sys\nfrom scripts import install_monitor_token, set_password\n"
           f"getpass.getpass = lambda prompt='': {WORD!r}\nsys.stdin.isatty = lambda: True\n"
           "assert set_password.main([]) == 0\nassert auth.password_state() == 'set'\n"
           "assert install_monitor_token.main([]) == 0\nassert install_monitor_token.main(['--rotate']) == 0\n"
           "assert set_password.main(['--status']) == 0\n"
           "import builtins\nbuiltins.input = lambda prompt='': 'remove'\n"
           "assert set_password.main(['--clear']) == 0\nassert auth.password_state() == 'unset'\n")
LEFT_OVER = {"PYTEST_ADDOPTS": "-q", "PYTEST_CURRENT_TEST": "tests/test_x.py::test_x (call)", "PYTEST_VERSION": "8"}


def _processes(rows: str) -> str:
    """Stands in for the list of running processes; {me} is the process that asks."""
    return ("import os, subprocess\nreal_run = subprocess.run\ndef run(args, **kw):\n"
            "    assert args[0] == '/bin/ps'\n"
            f"    out = {rows!r}.format(me=os.getpid(), parent=os.getppid())\n"
            "    return subprocess.CompletedProcess(args, 0, out, '')\nsubprocess.run = run\n")


@pytest.mark.parametrize("env", [{}, LEFT_OVER, {**LEFT_OVER, "TS_LIVE_SERVICE": "1"}])
def test_the_users_own_scripts_work(tmp_path, env):
    """Whatever stands in the user's shell, a test's left-over variables included."""
    shell = "    1     0 /sbin/launchd\n{parent}     1 -zsh\n{me} {parent} python -m scripts.set_password\n"
    out = _run(_processes(shell) + SCRIPTS, tmp_path, **env)
    assert out.returncode == 0, out.stderr
    assert [p.name for p in (tmp_path / "real").iterdir()] == [auth.MONITOR_TOKEN_FILE]


@pytest.mark.parametrize("broken", ["raise OSError('no ps')", "raise subprocess.TimeoutExpired('ps', 10)",
                                    "return subprocess.CompletedProcess(args, 0, 'x y z', '')"])
def test_when_it_cant_tell_the_users_script_goes_through(tmp_path, broken):
    out = _run(f"import subprocess\ndef run(args, **kw):\n    {broken}\nsubprocess.run = run\n" + SCRIPTS,
               tmp_path, **LEFT_OVER)
    assert out.returncode == 0, out.stderr


def _refused(out: subprocess.CompletedProcess, tmp_path: Path) -> None:
    assert out.returncode == 1 and "Refused: a test" in out.stderr, out.stderr
    assert not (tmp_path / "real").exists()


STARTED_BY_A_TEST = {"PYTEST_CURRENT_TEST": "tests/test_x.py::test_x (call)"}


def test_a_script_started_by_a_test_is_refused(tmp_path):
    """The pytest stands further up, with a shell in between."""
    rows = ("    1     0 /sbin/launchd\n  900     1 python -m pytest -q tests\n{parent}   900 /bin/sh -c x\n"
            "{me} {parent} python -m scripts.set_password\n")
    _refused(_run(_processes(rows) + SCRIPTS, tmp_path, **STARTED_BY_A_TEST), tmp_path)


def test_a_script_started_by_this_very_test_is_refused(tmp_path):
    """The same with the real list of processes."""
    try:
        subprocess.run(["/bin/ps", "-p", str(os.getpid())], capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"/bin/ps can't be used here (sandbox-exec refuses it): {exc}")
    _refused(_run(SCRIPTS, tmp_path, **STARTED_BY_A_TEST), tmp_path)


def test_only_the_scripts_say_they_are_the_users():
    said = {p.relative_to(BACKEND).as_posix() for folder in ("app", "scripts") for p in (BACKEND / folder).rglob("*.py")
            if "this_is_the_users_script()" in p.read_text() and p.name != "session.py"}
    assert said == {"scripts/set_password.py", "scripts/install_monitor_token.py"}


def test_the_app_only_reads_them():
    """So the guard can't stop the live app: no code of the app writes or removes these files."""
    for p in (BACKEND / "app").rglob("*.py"):
        if p.relative_to(BACKEND).as_posix() != "app/auth/session.py":
            assert not {"write_private(", "install_token(", "clear_password(", "set_password("} & {
                w for w in ("write_private(", "install_token(", "clear_password(", "set_password(") if w in p.read_text()}, p
