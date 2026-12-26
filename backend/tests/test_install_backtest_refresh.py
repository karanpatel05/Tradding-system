"""The one Mac backtest-refresh job (scripts/install_backtest_refresh.py) runs the same loop
as the VPS refresher, for every strategy, and replaces the three per-strategy jobs.
Pure checks: nothing here calls launchctl or touches ~/Library."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOOP = REPO / "deploy" / "backtest-refresher.sh"


def _installer():
    spec = importlib.util.spec_from_file_location(
        "install_backtest_refresh", REPO / "scripts" / "install_backtest_refresh.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_one_job_runs_the_shared_loop_from_the_live_checkout(tmp_path):
    I = _installer()
    repo, live, lib = tmp_path / "repo", tmp_path / "live", tmp_path / "Library"
    p = I.build_config(repo, live, lib)
    assert p["Label"] == "com.tradingsystem.backtest-refresh"
    assert p["ProgramArguments"] == ["/bin/sh", str(live / "deploy/backtest-refresher.sh")]
    env = p["EnvironmentVariables"]
    assert env["REFRESH_APP_DIR"] == str(live / "backend") == p["WorkingDirectory"]
    assert env["PYTHON"] == str(repo / ".venv/bin/python")
    assert env["HISTORY_CACHE_DIR"] == str(repo / "backend/data_cache")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    # Never the app: no live-service flag, no DB, no Tastytrade session of its own.
    assert not {"TS_LIVE_SERVICE", "DATABASE_URL"} & env.keys()
    assert p["RunAtLoad"] is True and p["KeepAlive"] is True
    assert p["ProcessType"] == "Background" and p["Nice"] > 0
    assert p["StandardOutPath"].endswith("com.tradingsystem.backtest-refresh.log")


def test_it_replaces_all_three_old_jobs():
    assert set(_installer().OLD_LABELS) == {
        "com.tradingsystem.qqq-backtest-refresh",
        "com.tradingsystem.spy-backtest-refresh",
        "com.tradingsystem.xsp-backtest-refresh",
    }


def test_the_old_installers_are_gone():
    assert not (REPO / "scripts/install_spy_backtest_refresh.py").exists()
    assert not (REPO / "backend/scripts/install_xsp_backtest_refresh.py").exists()


def test_loop_runs_every_strategy_in_its_own_loop_and_survives_sleep():
    text = LOOP.read_text()
    assert 'JOBS="${REFRESH_JOBS:-qqq xsp comparison}"' in text      # SPY retired
    assert '"$PYTHON" -u -m "scripts.refresh_${name}_backtest" --scheduled' in text
    assert 'run_job "$job" 2>&1 |' in text and text.rstrip().endswith("wait")
    assert "CHECK_SECONDS=300" in text and 'date +%s' in text     # wall-clock wait
    assert "TS_LIVE_SERVICE" not in text


def test_loop_script_parses():
    assert subprocess.run(["sh", "-n", str(LOOP)]).returncode == 0


# --------------------------------------------------------------------------- install()
def _fake_launchd(I, monkeypatch, loaded: set[str], fail_label: str | None = None):
    """Stand-in for /bin/launchctl: tracks loaded labels; bootstrap of fail_label fails."""
    calls = []

    def fake(*args, check=False):
        calls.append(args)
        verb, target = args[0], args[-1]
        label = target.split("/")[-1].removesuffix(".plist")
        rc = 0
        if verb == "print":
            rc = 0 if label in loaded else 1
        elif verb == "bootout":
            loaded.discard(label)
        elif verb == "bootstrap":
            if label == fail_label:
                rc = 1
            else:
                loaded.add(label)
        if check and rc:
            raise subprocess.CalledProcessError(rc, args)
        return subprocess.CompletedProcess(args, rc, "", "boom" if rc else "")

    monkeypatch.setattr(I, "launchctl", fake)
    monkeypatch.setattr(I.time, "sleep", lambda s: None)
    return calls


def _library(tmp_path):
    lib = tmp_path / "Library"
    agents = lib / "LaunchAgents"
    agents.mkdir(parents=True)
    for s in ("qqq", "xsp"):                       # spy's job is already gone on the Mac
        (agents / f"com.tradingsystem.{s}-backtest-refresh.plist").write_bytes(b"old-" + s.encode())
    return lib, agents


def test_install_retires_the_old_jobs_and_loads_the_new_one(tmp_path, monkeypatch):
    I = _installer()
    lib, agents = _library(tmp_path)
    loaded = {"com.tradingsystem.qqq-backtest-refresh", "com.tradingsystem.xsp-backtest-refresh"}
    _fake_launchd(I, monkeypatch, loaded)
    retired = I.install(lib, {"Label": I.LABEL})
    assert sorted(retired) == ["com.tradingsystem.qqq-backtest-refresh.plist",
                               "com.tradingsystem.xsp-backtest-refresh.plist"]
    assert loaded == {I.LABEL}
    assert sorted(p.name for p in agents.iterdir()) == [f"{I.LABEL}.plist"]
    moved = lib / "Application Support/TradingSystem/retired-launchagents"
    assert (moved / "com.tradingsystem.qqq-backtest-refresh.plist").read_bytes() == b"old-qqq"


def test_a_failed_load_puts_the_old_jobs_back_exactly(tmp_path, monkeypatch):
    I = _installer()
    lib, agents = _library(tmp_path)
    before = {p.name: p.read_bytes() for p in agents.iterdir()}
    loaded = {"com.tradingsystem.qqq-backtest-refresh", "com.tradingsystem.xsp-backtest-refresh"}
    _fake_launchd(I, monkeypatch, loaded, fail_label=I.LABEL)
    try:
        I.install(lib, {"Label": I.LABEL})
    except RuntimeError:
        pass
    else:
        raise AssertionError("a failed bootstrap must raise")
    # The old plists are back with their contents, both old jobs are loaded again, and
    # no half-installed new job is left behind.
    assert {p.name: p.read_bytes() for p in agents.iterdir()} == before
    assert loaded == {"com.tradingsystem.qqq-backtest-refresh",
                      "com.tradingsystem.xsp-backtest-refresh"}
    moved = lib / "Application Support/TradingSystem/retired-launchagents"
    assert not any(moved.iterdir())


def test_an_unloaded_old_job_is_retired_but_not_reloaded_on_rollback(tmp_path, monkeypatch):
    I = _installer()
    lib, agents = _library(tmp_path)
    loaded = {"com.tradingsystem.qqq-backtest-refresh"}        # xsp's plist exists, unloaded
    _fake_launchd(I, monkeypatch, loaded, fail_label=I.LABEL)
    try:
        I.install(lib, {"Label": I.LABEL})
    except RuntimeError:
        pass
    assert loaded == {"com.tradingsystem.qqq-backtest-refresh"}    # xsp stays unloaded
    assert (agents / "com.tradingsystem.xsp-backtest-refresh.plist").exists()
