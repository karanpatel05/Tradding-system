"""ADR-0030: the live service runs the released commit, and only release_live.sh moves it.

Everything runs on temporary repos with no network and no real service: launchctl, curl,
pgrep and npm are stand-ins on PATH, HOME is a temporary folder (so the release record
is too), the window check is a stand-in python in the temporary repo's .venv, and the app
is a stub run_web.sh that only prints what it was started with. A "restart" (the
launchctl stand-in's kickstart) runs the real scripts/run_live.sh, as launchd would.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REAL = Path(__file__).resolve().parents[2]
ET = ZoneInfo("America/New_York")

RUN_WEB_STUB = """#!/usr/bin/env bash
echo "RUN_WEB sha=$(git -C "$(dirname "$0")/.." rev-parse HEAD) running=$TS_RELEASE_RUNNING recorded=$TS_RELEASE_RECORDED problem=$TS_RELEASE_PROBLEM"
"""

# The window stand-in: answers from a file the test writes (never used by the real command,
# which runs the real repo's .venv python on scripts/release_window.py).
FAKE_PYTHON = """#!/usr/bin/env bash
state="$(cat "{ctl}/window" 2>/dev/null || echo open)"
[[ -f "{ctl}/window_sleep" ]] && sleep "$(cat "{ctl}/window_sleep")"
echo "$state: test window"
case "$state" in open) exit 0;; closed) exit 1;; no_touch) exit 2;; *) exit 7;; esac
"""

LAUNCHCTL = """#!/usr/bin/env bash
echo "$*" >> "{ctl}/launchctl.calls"
if [[ "$1" == print ]]; then              # the service's pid changes at each restart
  echo "	pid = $(cat "{ctl}/pid" 2>/dev/null || echo 100)"
  exit 0
fi
if [[ "$1" == kickstart ]]; then
  [[ -f "{ctl}/kickstart_fail" ]] && exit 1
  echo $(( $(cat "{ctl}/pid" 2>/dev/null || echo 100) + 1 )) > "{ctl}/pid"
  # A restart: launchd runs the installed launcher, which starts the app.
  TS_REPO="{repo}" TS_LIVE="{live}" bash "{repo}/scripts/run_live.sh" >> "{ctl}/service.log" 2>&1
  touch "{ctl}/restarted"
fi
exit 0
"""

CURL = """#!/usr/bin/env bash
echo "$*" >> "{ctl}/curl.calls"
[[ -f "{ctl}/restarted" ]] || exit 7          # the app isn't answering
cat "{ctl}/health" 2>/dev/null || echo '{{"status":"ok","trader":true,"settings_writable":true}}'
"""

PGREP = """#!/usr/bin/env bash
[[ -f "{ctl}/refresh_running" ]] && exit 0
exit 1
"""

# The clock check (09:40-09:50 ET by `date +%u%H%M`): a fixed Saturday noon unless the test
# sets ctl/clock (weekday 1-7 then HHMM); every other date call is the real one.
DATE = """#!/usr/bin/env bash
if [[ "$1" == "+%u%H%M" ]]; then cat "{ctl}/clock" 2>/dev/null || echo 61200; exit 0; fi
exec /bin/date "$@"
"""

NPM = """#!/usr/bin/env bash
case "$1" in ci) mkdir -p node_modules;; run) mkdir -p dist;; esac
"""


def _write_exec(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


class Rig:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.repo = tmp / "repo"
        self.live = tmp / "repo-live"
        self.home = tmp / "home"
        self.ctl = tmp / "ctl"
        self.bin = tmp / "bin"
        self.record = self.home / "Library/Application Support/TradingSystem/released"
        for d in (self.home, self.ctl, self.bin):
            d.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        _git(self.repo, "config", "user.email", "t@example.invalid")
        _git(self.repo, "config", "user.name", "t")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        for name in ("run_live.sh", "release_live.sh", "release_window.py", "install_autostart.sh"):
            _write_exec(self.repo / "scripts" / name, (REAL / "scripts" / name).read_text())
        _write_exec(self.repo / "scripts/run_web.sh", RUN_WEB_STUB)
        (self.repo / "frontend").mkdir()
        (self.repo / "frontend/package-lock.json").write_text("{}\n")
        (self.repo / "backend").mkdir()
        (self.repo / "backend/.env").write_text("")
        (self.repo / "backend/README").write_text("stand-in backend\n")
        (self.repo / ".gitignore").write_text(".venv/\nbackend/.env\nnode_modules/\ndist/\n")
        _write_exec(self.repo / ".venv/bin/python", FAKE_PYTHON.format(ctl=self.ctl))
        fmt = dict(ctl=self.ctl, repo=self.repo, live=self.live)
        _write_exec(self.bin / "launchctl", LAUNCHCTL.format(**fmt))
        _write_exec(self.bin / "curl", CURL.format(**fmt))
        _write_exec(self.bin / "pgrep", PGREP.format(**fmt))
        _write_exec(self.bin / "npm", NPM)
        _write_exec(self.bin / "date", DATE.format(**fmt))
        self.c1 = self.commit("one")
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "fetch", "-q", "origin")

    def commit(self, label: str) -> str:
        (self.repo / "VERSION").write_text(label + "\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", f"Merge pull request #{len(label)} from x/{label}")
        return _git(self.repo, "rev-parse", "HEAD")

    def push(self) -> None:
        _git(self.repo, "push", "-q", "origin", "main")

    def env(self) -> dict:
        return {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
                "TS_REPO": str(self.repo), "TS_LIVE": str(self.live)}

    def launcher(self) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.repo / "scripts/run_live.sh")], env=self.env(),
                              capture_output=True, text=True, timeout=60)

    def release(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.repo / "scripts/release_live.sh"), *args],
                              env=self.env(), capture_output=True, text=True, timeout=120)

    def write_record(self, released: str, previous: str = "") -> None:
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text(f"released={released}\nprevious={previous}\n")

    def read_record(self) -> tuple[str, str]:
        lines = dict(line.split("=", 1) for line in self.record.read_text().splitlines())
        return lines["released"], lines["previous"]

    def running(self) -> str:
        return _git(self.live, "rev-parse", "HEAD")

    def kickstarts(self) -> int:
        calls = self.ctl / "launchctl.calls"
        return calls.read_text().count("kickstart") if calls.exists() else 0

    def set(self, name: str, value: str = "") -> None:
        (self.ctl / name).write_text(value)

    def clear(self, name: str) -> None:
        (self.ctl / name).unlink(missing_ok=True)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _last(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout.strip().splitlines()[-1]


# ---------------------------------------------------------------- the launcher

def test_main_moves_ahead_and_a_start_still_serves_the_released_commit(rig):
    rig.write_record(rig.c1)
    c2 = rig.commit("two")
    rig.push()
    _git(rig.repo, "fetch", "-q", "origin")
    out = rig.launcher()
    assert out.returncode == 0, out.stderr
    assert f"RUN_WEB sha={rig.c1} running={rig.c1} recorded={rig.c1} problem=" in out.stdout
    assert rig.running() == rig.c1 != c2


def test_the_launcher_never_contacts_github(rig):
    rig.write_record(rig.c1)
    _git(rig.repo, "remote", "set-url", "origin", "https://invalid.invalid/none.git")
    out = rig.launcher()
    assert out.returncode == 0 and "fetch" not in out.stdout + out.stderr
    assert "git -C \"$REPO\" fetch" not in (REAL / "scripts/run_live.sh").read_text()


@pytest.mark.parametrize("record, problem, detail", [
    (None, "record_missing", "no release record"),
    ("", "record_unusable", "the release record is damaged"),
    ("released=abc123\n", "record_unusable", "the release record is damaged"),          # cut short
    ("released=" + "a" * 40 + "\n", "record_unusable", "the release record is damaged"),  # no previous
    ("garbage\n", "record_unusable", "the release record is damaged"),
    ("released={c1}\nreleased={c1}\nprevious=\n", "record_unusable", "the release record is damaged"),
    ("released=" + "b" * 40 + "\nprevious=\n", "record_unusable", "which the repo doesn't have"),
])
def test_an_unusable_record_starts_the_checkouts_commit_and_reports_it(rig, record, problem,
                                                                        detail):
    rig.write_record(rig.c1)
    assert rig.launcher().returncode == 0                  # the checkout exists, on c1
    rig.commit("two")
    rig.push()
    _git(rig.repo, "fetch", "-q", "origin")
    if record is None:
        rig.record.unlink()
    else:
        rig.record.write_text(record.format(c1=rig.c1))
    out = rig.launcher()
    assert out.returncode == 0, out.stderr
    run_web = [line for line in out.stdout.splitlines() if line.startswith("RUN_WEB")][0]
    # The app gets a fixed code and full shas; the words go to the service log.
    assert run_web.endswith(f"sha={rig.c1} running={rig.c1} recorded= problem={problem}")
    assert detail in out.stdout and "started the live checkout's commit" in out.stdout
    assert rig.running() == rig.c1                         # never the newest main


def test_no_record_and_no_checkout_starts_nothing(rig):
    out = rig.launcher()
    assert out.returncode == 1
    assert "RUN_WEB" not in out.stdout and "not starting" in out.stdout
    assert not rig.live.exists()


def test_the_first_start_creates_and_locks_the_live_checkout(rig):
    rig.write_record(rig.c1)
    assert rig.launcher().returncode == 0
    assert rig.running() == rig.c1
    assert "locked" in _git(rig.repo, "worktree", "list", "--porcelain")


def test_a_start_locks_a_checkout_made_by_hand(rig):
    # Today's live checkout was made by the old launcher and isn't locked.
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    assert "locked" not in _git(rig.repo, "worktree", "list", "--porcelain")
    rig.write_record(rig.c1)
    assert rig.launcher().returncode == 0
    assert "locked" in _git(rig.repo, "worktree", "list", "--porcelain")


# ---------------------------------------------------------------- release

def _released_on(rig, sha):
    rig.write_record(sha)
    assert rig.launcher().returncode == 0


def test_release_twice_then_rollback_goes_back_to_the_right_commit(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); c3 = rig.commit("three"); rig.push()
    first = rig.release("release", c2)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _last(first) == f"RELEASED {c2[:7]}: trader true"
    assert rig.read_record() == (c2, rig.c1) and rig.running() == c2
    second = rig.release("release", c3)
    assert _last(second) == f"RELEASED {c3[:7]}: trader true"
    assert rig.read_record() == (c3, c2) and rig.running() == c3
    back = rig.release("rollback", "--to", c2[:7])
    assert _last(back) == f"RELEASED {c2[:7]}: trader true"
    assert rig.read_record() == (c2, c3) and rig.running() == c2
    assert rig.kickstarts() == 3


def test_release_lists_the_pull_requests_it_puts_live(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("twotwo"); rig.push()
    out = rig.release("release", c2)
    assert "this puts live:" in out.stdout and "Merge pull request #6 from x/twotwo" in out.stdout


def test_releasing_the_released_commit_keeps_the_record(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.release("release", c2)
    again = rig.release("release", c2)
    assert _last(again) == f"RELEASED {c2[:7]}: trader true"
    assert rig.read_record() == (c2, rig.c1)              # the way back isn't lost


@pytest.mark.parametrize("bad", ["missing", "damaged"])
def test_releasing_over_a_bad_record_keeps_the_way_back(rig, bad):
    _released_on(rig, rig.c1)                              # c1 runs
    if bad == "missing":
        rig.record.unlink()
    else:
        rig.record.write_text("released=abc\n")
    c2 = rig.commit("two"); rig.push()
    out = rig.release("release", c2)
    assert _last(out) == f"RELEASED {c2[:7]}: trader true", out.stdout + out.stderr
    assert rig.read_record() == (c2, rig.c1)               # the commit that was running
    back = rig.release("rollback", "--to", rig.c1[:7])
    assert _last(back) == f"RELEASED {rig.c1[:7]}: trader true" and rig.running() == rig.c1


def test_no_answer_yet_advice_depends_on_the_command():
    text = (REAL / "scripts/release_live.sh").read_text()
    after = text[text.index('if [[ "$ACTION" == rollback ]]; then'):]
    rollback_line, release_line = after.splitlines()[1], after.splitlines()[3]
    assert "don't run rollback again" in rollback_line
    assert "then consider rollback" in release_line and "don't run rollback" not in release_line


def test_releasing_over_a_record_naming_an_unknown_commit_keeps_the_way_back(rig):
    _released_on(rig, rig.c1)                              # c1 runs
    rig.record.write_text("released=" + "b" * 40 + f"\nprevious={rig.c1}\n")
    c2 = rig.commit("two"); rig.push()
    out = rig.release("release", c2)
    assert _last(out) == f"RELEASED {c2[:7]}: trader true", out.stdout + out.stderr
    assert rig.read_record() == (c2, rig.c1)               # never the unknown bbbb…
    back = rig.release("rollback", "--to", rig.c1[:7])
    assert back.returncode == 0 and rig.running() == rig.c1


def test_status_on_a_record_naming_an_unknown_commit(rig):
    _released_on(rig, rig.c1)
    rig.record.write_text("released=" + "b" * 40 + "\nprevious=\n")
    out = rig.release("status")
    assert "names a commit the repo doesn't have" in out.stdout
    assert f"next start runs the live checkout's commit {rig.c1[:7]}" in out.stdout


def test_a_failed_restart_over_a_damaged_record_puts_those_bytes_back(rig):
    _released_on(rig, rig.c1)
    rig.record.write_text("released=abc\n")
    c2 = rig.commit("two"); rig.push()
    rig.set("kickstart_fail")
    out = rig.release("release", c2)
    assert out.returncode == 5 and "as it was before" in _last(out)
    assert rig.record.read_text() == "released=abc\n"
    assert not (rig.record.parent / "released.undo").exists()


def test_release_refuses_a_commit_not_on_origin_main(rig):
    _released_on(rig, rig.c1)
    local_only = rig.commit("local")                       # never pushed
    out = rig.release("release", local_only)
    assert out.returncode == 2 and "isn't on origin/main" in _last(out)
    assert rig.read_record() == (rig.c1, "") and rig.kickstarts() == 0


@pytest.mark.parametrize("state", ["closed", "no_touch", "broken"])
def test_release_refuses_a_closed_or_unreadable_window(rig, state):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("window", state)
    out = rig.release("release", c2)
    assert out.returncode == 2 and "window isn't open" in _last(out)
    assert rig.read_record() == (rig.c1, "") and rig.kickstarts() == 0


def test_release_refuses_while_a_backtest_refresh_runs(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("refresh_running")
    out = rig.release("release", c2)
    assert out.returncode == 2 and "backtest refresh is running" in _last(out)
    assert rig.read_record() == (rig.c1, "") and rig.kickstarts() == 0


def test_killed_before_the_write_changes_nothing(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("window_sleep", "20")                          # stuck in the window check
    proc = subprocess.Popen(["bash", str(rig.repo / "scripts/release_live.sh"), "release", c2],
                            env=rig.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    time.sleep(2)
    assert proc.poll() is None, "the release should still be in its window check"
    os.killpg(proc.pid, signal.SIGTERM)
    proc.wait(timeout=10)
    assert rig.read_record() == (rig.c1, "") and rig.kickstarts() == 0
    assert not list(rig.record.parent.glob("released.tmp.*"))
    assert not (rig.record.parent / "release_live.lock").exists()    # the lock went with it


def test_a_failed_restart_puts_the_old_record_back(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("kickstart_fail")
    out = rig.release("release", c2)
    assert out.returncode == 5 and "the record is as it was before" in _last(out)
    assert rig.read_record() == (rig.c1, "") and rig.running() == rig.c1


def test_trader_false_after_the_restart_is_reported(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("health", '{"status":"ok","trader":false,"settings_writable":false}')
    out = rig.release("release", c2)
    assert out.returncode == 3 and "TRADER FALSE" in _last(out)
    assert rig.read_record() == (c2, rig.c1)               # released; the user decides on a rollback


# ---------------------------------------------------------------- rollback

def _two_releases(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    assert rig.release("release", c2).returncode == 0
    return c2


def test_rollback_works_with_github_and_the_app_unreachable(rig):
    c2 = _two_releases(rig)
    _git(rig.repo, "remote", "set-url", "origin", "https://invalid.invalid/none.git")
    rig.clear("restarted")                                 # the app isn't answering now
    calls_before = (rig.ctl / "curl.calls").read_text().count("\n")
    out = rig.release("rollback", "--to", rig.c1[:7])
    assert _last(out) == f"RELEASED {rig.c1[:7]}: trader true", out.stdout + out.stderr
    assert rig.read_record() == (rig.c1, c2) and rig.running() == rig.c1
    # The app is only asked after the restart, to report how it came back.
    curl_after = (rig.ctl / "curl.calls").read_text().count("\n") - calls_before
    assert curl_after >= 1 and rig.kickstarts() == 2


def test_rollback_only_warns_about_a_running_refresh(rig):
    _two_releases(rig)
    rig.set("refresh_running")
    out = rig.release("rollback", "--to", rig.c1[:7])
    assert out.returncode == 0 and "WARNING: a backtest refresh is running" in out.stdout
    assert rig.read_record()[0] == rig.c1


def test_rollback_in_the_closed_window_needs_the_explicit_option(rig):
    c2 = _two_releases(rig)
    rig.set("window", "closed")
    plain = rig.release("rollback", "--to", rig.c1[:7])
    assert plain.returncode == 2 and "needs --closed-window" in _last(plain)
    assert rig.read_record() == (c2, rig.c1)
    forced = rig.release("rollback", "--to", rig.c1[:7], "--closed-window")
    assert forced.returncode == 0 and rig.read_record() == (rig.c1, c2)


def test_rollback_never_starts_from_0940_to_0950_even_with_the_option(rig):
    c2 = _two_releases(rig)
    rig.set("window", "no_touch")
    out = rig.release("rollback", "--to", rig.c1[:7], "--closed-window")
    assert out.returncode == 2 and "09:45-09:50" in _last(out)
    assert rig.read_record() == (c2, rig.c1) and rig.kickstarts() == 1


def test_two_release_runs_never_overlap(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.set("window_sleep", "8")
    first = subprocess.Popen(["bash", str(rig.repo / "scripts/release_live.sh"), "release", c2],
                             env=rig.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    time.sleep(2)
    second = rig.release("rollback", "--to", rig.c1[:7])
    assert second.returncode == 2 and "another release_live.sh" in _last(second)
    rig.clear("window_sleep")
    out, _ = first.communicate(timeout=120)
    assert out.strip().splitlines()[-1] == f"RELEASED {c2[:7]}: trader true"
    assert not (rig.record.parent / "release_live.lock").exists()


def test_a_stale_lock_is_taken_over(rig):
    _released_on(rig, rig.c1)
    lock = rig.record.parent / "release_live.lock"
    lock.mkdir()
    (lock / "pid").write_text("999999\n")                 # a process that's gone
    c2 = rig.commit("two"); rig.push()
    out = rig.release("release", c2)
    assert "removing a stale lock" in out.stdout and _last(out).startswith("RELEASED")


def test_a_rollback_must_name_where_it_goes(rig):
    c2 = _two_releases(rig)
    plain = rig.release("rollback")
    assert plain.returncode == 2 and f"rollback --to {rig.c1[:7]}" in _last(plain)
    wrong = rig.release("rollback", "--to", c2[:7])
    assert wrong.returncode == 2 and "isn't the previous commit" in _last(wrong)
    assert rig.read_record() == (c2, rig.c1) and rig.kickstarts() == 1


def test_a_second_rollback_is_never_silent(rig):
    c2 = _two_releases(rig)                                # c2 is the bad release
    assert rig.release("rollback", "--to", rig.c1[:7]).returncode == 0
    again = rig.release("rollback")                        # would go FORWARD to c2
    assert again.returncode == 2 and f"previous commit {c2[:7]} is NEWER" in _last(again)
    assert rig.read_record() == (rig.c1, c2) and rig.running() == rig.c1


@pytest.mark.parametrize("window", ["closed", "broken"])
def test_the_clock_alone_stops_a_rollback_at_0942(rig, window):
    # Even if the window check can't run ("broken" reads as closed), --closed-window
    # never starts a rollback at 09:40-09:50 ET.
    c2 = _two_releases(rig)
    rig.set("window", window)
    rig.set("clock", "10942")                              # Monday 09:42 ET
    out = rig.release("rollback", "--to", rig.c1[:7], "--closed-window")
    assert out.returncode == 2 and "by the clock alone" in _last(out)
    assert rig.read_record() == (c2, rig.c1) and rig.kickstarts() == 1
    rig.set("clock", "60942")                              # Saturday 09:42: no rule
    rig.set("window", "open")
    assert rig.release("rollback", "--to", rig.c1[:7]).returncode == 0


def test_a_bare_rollback_after_a_rollback_warns_it_goes_forward(rig):
    c2 = _two_releases(rig)
    assert rig.release("rollback", "--to", rig.c1[:7]).returncode == 0   # record (c1, c2)
    again = rig.release("rollback")
    assert again.returncode == 2 and "NEWER" in _last(again) and "FORWARD" in _last(again)
    assert "run: release_live.sh rollback --to" not in _last(again)


def test_a_lock_held_by_a_pid_that_isnt_release_live_is_stale(rig):
    _released_on(rig, rig.c1)
    lock = rig.record.parent / "release_live.lock"
    lock.mkdir()
    other = subprocess.Popen(["sleep", "60"])              # alive, but not release_live
    (lock / "pid").write_text(f"{other.pid}\n")
    c2 = rig.commit("two"); rig.push()
    try:
        out = rig.release("release", c2)
    finally:
        other.kill(); other.wait()
    assert "removing a stale lock" in out.stdout and _last(out).startswith("RELEASED")


def test_rollback_without_a_previous_commit_refuses(rig):
    _released_on(rig, rig.c1)
    out = rig.release("rollback", "--to", "abcdef1")
    assert out.returncode == 2 and "no previous commit" in _last(out)


# ---------------------------------------------------------------- status and init

def test_status_says_when_the_next_start_differs_from_what_runs(rig):
    _released_on(rig, rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.write_record(c2, rig.c1)                           # as if killed between write and restart
    out = rig.release("status")
    assert f"next start runs {c2[:7]} (the record differs" in out.stdout
    assert f"running:  {rig.c1}" in out.stdout and f"released: {c2}" in out.stdout


def test_status_reads_the_record_like_the_launcher(rig):
    _released_on(rig, rig.c1)
    rig.record.write_text(f"released={rig.c1}\nreleased={rig.c1}\nprevious=\n")
    out = rig.release("status")
    assert "record:   DAMAGED" in out.stdout and "released: none" in out.stdout
    assert f"next start runs the live checkout's commit {rig.c1[:7]}" in out.stdout


def test_status_with_the_record_matching_what_runs(rig):
    _released_on(rig, rig.c1)
    out = rig.release("status")
    assert f"next start runs {rig.c1[:7]} (the same as now)" in out.stdout


def test_init_records_what_runs_once_and_never_restarts(rig):
    rig.write_record(rig.c1)
    assert rig.launcher().returncode == 0
    rig.record.unlink()
    out = rig.release("init")
    assert out.returncode == 0 and rig.read_record() == (rig.c1, "") and rig.kickstarts() == 0
    assert rig.release("init").returncode == 2             # never over an existing record


# ---------------------------------------------------------------- the first install

def _install(rig, *args, env=None):
    return subprocess.run(["bash", str(rig.repo / "scripts/install_autostart.sh"), *args],
                          env={**rig.env(), **(env or {})}, capture_output=True, text=True,
                          timeout=120)


def _plist(rig):
    return (rig.home / "Library/LaunchAgents/com.tradingsystem.web.plist").read_text()


def test_an_install_ignores_a_mode_in_the_shell_and_keeps_backups(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    assert _install(rig, "--account-mode", "live").returncode == 0
    assert "<key>ALPACA_ACCOUNT_MODE</key><string>live</string>" in _plist(rig)
    out = _install(rig, env={"ALPACA_ACCOUNT_MODE": "paper"})
    assert out.returncode == 0 and "is ignored; keeping live" in out.stderr
    assert "<key>ALPACA_ACCOUNT_MODE</key><string>live</string>" in _plist(rig)
    backups = rig.home / "Library/Application Support/TradingSystem/backups"
    assert list(backups.glob("com.tradingsystem.web.plist.before-install-*"))
    assert list(backups.glob("run_live.sh.before-install-*"))


def test_a_reinstall_refuses_while_the_window_is_closed(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    assert _install(rig).returncode == 0
    before = _plist(rig)
    rig.set("window", "closed")
    out = _install(rig)
    assert out.returncode == 1 and "window isn't open" in out.stderr
    assert _plist(rig) == before and (rig.ctl / "launchctl.calls").read_text().count("bootstrap") == 1


def test_a_first_install_refuses_at_0942_and_takes_no_extra_arguments(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    rig.set("clock", "20942")                              # Tuesday 09:42 ET
    out = _install(rig)
    assert out.returncode == 1 and "09:40-09:50" in out.stderr
    rig.clear("clock")
    assert _install(rig, "--account-mode").returncode == 1
    assert _install(rig, "--account-mode", "live", "extra").returncode == 1
    assert not (rig.home / "Library/LaunchAgents/com.tradingsystem.web.plist").exists()


def test_an_install_copies_the_committed_launcher_not_a_local_edit(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    launcher = rig.repo / "scripts/run_live.sh"
    launcher.write_text(launcher.read_text() + "\n# LOCAL EDIT\n")
    assert _install(rig).returncode == 0
    installed = (rig.home / "Library/Application Support/TradingSystem/run_live.sh").read_text()
    assert "LOCAL EDIT" not in installed


def test_an_install_warns_when_the_record_differs_from_what_runs(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.write_record(c2, rig.c1)
    out = _install(rig)
    assert out.returncode == 0 and f"the record names {c2[:7]}" in out.stderr


def test_an_install_refuses_a_checkout_not_on_origin_main(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    rig.commit("devonly")                                  # never pushed
    out = _install(rig)
    assert out.returncode == 1 and "isn't on origin/main" in out.stderr
    assert not (rig.home / "Library/LaunchAgents/com.tradingsystem.web.plist").exists()


def test_a_first_install_keeps_the_paper_default(rig):
    # No plist yet: PlistBuddy's error text must not be read as the account mode.
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    out = _install(rig)
    assert out.returncode == 0, out.stdout + out.stderr
    plist = (rig.home / "Library/LaunchAgents/com.tradingsystem.web.plist").read_text()
    assert "<key>ALPACA_ACCOUNT_MODE</key><string>paper</string>" in plist
    assert "<key>RUN_WEB_HOST</key><string>127.0.0.1</string>" in plist


def test_the_first_install_records_the_commit_that_runs_now(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    rig.commit("two"); rig.push()                           # main is ahead
    out = _install(rig)
    assert out.returncode == 0, out.stdout + out.stderr
    assert rig.read_record() == (rig.c1, "")
    plist = (rig.home / "Library/LaunchAgents/com.tradingsystem.web.plist").read_text()
    assert "TS_BRANCH" not in plist and str(rig.repo) in plist
    assert "bootstrap" in (rig.ctl / "launchctl.calls").read_text()


def test_an_install_never_touches_an_existing_record(rig):
    _git(rig.repo, "worktree", "add", "-q", "--detach", str(rig.live), rig.c1)
    c2 = rig.commit("two"); rig.push()
    rig.write_record(c2, rig.c1)
    assert _install(rig).returncode == 0
    assert rig.read_record() == (c2, rig.c1)


def test_an_install_with_no_checkout_and_no_record_warns(rig):
    out = _install(rig)
    assert "no release record and no live checkout" in out.stderr
    assert not rig.record.exists()


# ---------------------------------------------------------------- the window rule

def _w():
    sys.path.insert(0, str(REAL / "scripts"))
    import release_window
    return release_window


def _at(h, m, s=0, day=(2026, 12, 28)):
    return datetime(*day, h, m, s, tzinfo=ET)


@pytest.mark.parametrize("now, state", [
    (_at(9, 14, 59), "open"), (_at(9, 15), "closed"), (_at(9, 29, 59), "closed"),
    (_at(9, 30), "closed"), (_at(9, 39, 59), "closed"),
    (_at(9, 40), "no_touch"), (_at(9, 44, 59), "no_touch"), (_at(9, 45), "no_touch"),
    (_at(9, 49, 59), "no_touch"), (_at(9, 50), "closed"),
    (_at(16, 0), "closed"), (_at(17, 4, 59), "closed"), (_at(17, 5), "open"), (_at(22, 0), "open"),
])
def test_window_on_a_normal_day(now, state):
    w = _w()
    assert w.decide(now, _at(16, 0))[0] == state


@pytest.mark.parametrize("now, state", [
    (_at(13, 0, day=(2026, 12, 24)), "closed"), (_at(14, 4, 59, day=(2026, 12, 24)), "closed"),
    (_at(14, 5, day=(2026, 12, 24)), "open"),
])
def test_window_on_a_half_day(now, state):
    w = _w()
    assert w.decide(now, _at(13, 0, day=(2026, 12, 24)))[0] == state


def test_window_on_a_holiday_or_weekend_is_open():
    w = _w()
    assert w.decide(_at(11, 0, day=(2026, 12, 25)), None)[0] == "open"


def test_the_strict_rule_treats_every_weekday_as_trading_to_1705():
    w = _w()
    assert w.strict_close(datetime(2026, 12, 25).date()).hour == 16      # even a holiday
    assert w.strict_close(datetime(2026, 12, 26).date()) is None         # Saturday
    assert w.decide(_at(17, 0, day=(2026, 12, 25)),
                    w.strict_close(datetime(2026, 12, 25).date()))[0] == "closed"


def test_an_unreadable_or_uncovered_calendar_uses_the_strict_rule(tmp_path):
    # A stand-in backend whose calendar has no data for any day (a failed build).
    svc = tmp_path / "backend/app/services"
    svc.mkdir(parents=True)
    (tmp_path / "backend/app/__init__.py").write_text("")
    (svc / "__init__.py").write_text("")
    marker = tmp_path / "alerted"
    (svc / "trading_calendar.py").write_text(
        "from pathlib import Path\n"
        f"def _alert(kind, message):\n    Path({str(marker)!r}).write_text(kind)\n"
        "def covered(d):\n    _alert('calendar_build_failed', 'x')\n    return False\n"
        "def session_close(d):\n    return None\n")
    script = REAL / "scripts/release_window.py"
    for backend in (tmp_path / "backend", tmp_path / "missing"):
        out = subprocess.run([sys.executable, str(script), str(backend)], capture_output=True,
                             text=True, timeout=30)
        assert "strict 17:05 rule" in out.stdout, out.stdout + out.stderr
    assert not marker.exists()                  # the check never raises the app's alert


def test_the_window_has_no_outside_override():
    text = (REAL / "scripts/release_window.py").read_text()
    assert "os.environ" not in text and "getenv" not in text
    assert "datetime.now(ET)" in text
