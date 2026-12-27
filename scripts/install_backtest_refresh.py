#!/usr/bin/env python3
"""Install the one daily backtest-refresh job (QQQ, XSP and the Backtests tab) as a macOS user job.

The job, com.tradingsystem.backtest-refresh, runs deploy/backtest-refresher.sh from the
live checkout: the same loop as the VPS's docker compose "refresher" service. Each strategy
runs in its own loop with its own timing rules and lock, at login and then daily at
06:15 ET, so one strategy's failure never blocks the others.

It replaces the three older jobs (com.tradingsystem.{qqq,spy,xsp}-backtest-refresh; SPY
is retired and not refreshed any more, its data files stay on disk):
installing unloads them and moves their plists to
~/Library/Application Support/TradingSystem/retired-launchagents/ (restored if loading the
new job fails).

    python3 scripts/install_backtest_refresh.py            # print the job, change nothing
    python3 scripts/install_backtest_refresh.py --install  # retire the old jobs, load this one
    python3 scripts/install_backtest_refresh.py --install --rotate-token  # and a new token

Installing also creates the refresher's token (ADR-0023), 0600, in
~/Library/Application Support/TradingSystem/refresher.token, if it isn't there yet: the
XSP refresher sends it to read GET /api/market/bars once the app login is on, and the app
accepts it on no other route. It is never printed.
"""

import argparse
import os
import plistlib
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

LABEL = "com.tradingsystem.backtest-refresh"
OLD_LABELS = tuple(f"com.tradingsystem.{s}-backtest-refresh" for s in ("qqq", "spy", "xsp"))


def build_config(repo: Path, live: Path, library: Path) -> dict:
    """The LaunchAgent for one loop per strategy, run from the live checkout."""
    backend = live / "backend"
    return {
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", str(live / "deploy/backtest-refresher.sh")],
        "WorkingDirectory": str(backend),
        "EnvironmentVariables": {
            "REFRESH_APP_DIR": str(backend),
            "PYTHON": str(repo / ".venv/bin/python"),
            "HISTORY_CACHE_DIR": str(repo / "backend/data_cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,                 # catch up at login
        "KeepAlive": True,                 # the loop is long-lived; restart it if it dies
        "ThrottleInterval": 1800,
        "ProcessType": "Background",       # background work never competes with trading
        "Nice": 10,
        "StandardOutPath": str(library / f"Logs/{LABEL}.log"),
        "StandardErrorPath": str(library / f"Logs/{LABEL}.err.log"),
    }


def job_config(library: Path) -> dict:
    with (library / "LaunchAgents/com.tradingsystem.web.plist").open("rb") as stream:
        web_env = plistlib.load(stream)["EnvironmentVariables"]
    repo, live = Path(web_env["TS_REPO"]), Path(web_env["TS_LIVE"])
    config = build_config(repo, live, library)
    missing = [p for p in (live / "deploy/backtest-refresher.sh",
                           *(live / f"backend/scripts/refresh_{s}_backtest.py"
                             for s in ("qqq", "xsp", "comparison")))
               if not p.is_file()]
    if missing or not os.access(repo / ".venv/bin/python", os.X_OK):
        raise SystemExit("Restart the live service onto a release that contains "
                         f"{', '.join(map(str, missing)) or 'the venv'} first.")
    return config


def write_plist(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        try:
            stream.write(data)
            stream.flush()
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


TOKEN_FILE = "Application Support/TradingSystem/refresher.token"


def ensure_refresher_token(library: Path, rotate: bool = False) -> bool:
    """Write a new random token (0600, atomically) unless one exists. True if written."""
    path = library / TOKEN_FILE
    if path.exists() and not rotate:
        return False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def launchctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True,
                          check=check)


def bootstrap(domain: str, path: Path) -> None:
    # launchd can briefly retain a previous job while a bootout finishes.
    for attempt in range(5):
        result = launchctl("bootstrap", domain, str(path))
        if result.returncode == 0:
            return
        if attempt < 4:
            time.sleep(1)
    raise RuntimeError(result.stderr.strip() or f"Could not load {path.name}")


def install(library: Path, config: dict) -> list[str]:
    domain = f"gui/{os.getuid()}"
    agents = library / "LaunchAgents"
    retired = library / "Application Support/TradingSystem/retired-launchagents"
    path = agents / f"{LABEL}.plist"
    (library / "Logs").mkdir(exist_ok=True)

    # 1. Retire the old per-strategy jobs first, so no strategy runs twice.
    moved: list[tuple[Path, Path, bool]] = []
    for label in OLD_LABELS:
        old = agents / f"{label}.plist"
        loaded = launchctl("print", f"{domain}/{label}").returncode == 0
        if loaded:
            launchctl("bootout", f"{domain}/{label}")
        if old.exists():
            retired.mkdir(parents=True, exist_ok=True)
            dest = retired / old.name
            shutil.move(str(old), dest)
            moved.append((old, dest, loaded))

    # 2. Load the one job (replacing an earlier copy of it), or put the old jobs back.
    previous = path.read_bytes() if path.exists() else None
    try:
        if launchctl("print", f"{domain}/{LABEL}").returncode == 0:
            launchctl("bootout", f"{domain}/{LABEL}", check=True)
        write_plist(path, plistlib.dumps(config))
        launchctl("enable", f"{domain}/{LABEL}", check=True)
        bootstrap(domain, path)
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            write_plist(path, previous)
        for old, dest, loaded in moved:
            shutil.move(str(dest), old)
            if loaded:
                bootstrap(domain, old)
        raise
    return [old.name for old, _, _ in moved]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--install", action="store_true",
                        help="retire the old per-strategy jobs and load this one")
    parser.add_argument("--rotate-token", action="store_true",
                        help="with --install: replace the refresher's app token")
    args = parser.parse_args()
    library = Path.home() / "Library"
    config = job_config(library)
    if not args.install:
        print(plistlib.dumps(config).decode())
        return
    if ensure_refresher_token(library, rotate=args.rotate_token):
        print(f"Refresher token written to ~/Library/{TOKEN_FILE} (0600).")
    retired = install(library, config)
    print(f"{LABEL} is installed and loaded: QQQ and XSP refresh at login and daily "
          "at 06:15 ET, each with its own timing rules.")
    if retired:
        print("Retired: " + ", ".join(retired)
              + " (moved to ~/Library/Application Support/TradingSystem/retired-launchagents/)")
    print(f"Output: {config['StandardOutPath']}")


if __name__ == "__main__":
    main()
