"""The launchd job that keeps the XSP full backtest current (scripts.refresh_xsp_backtest).

It starts at 06:15 ET (catches up on any missed session before the open), then waits and
publishes the day's session at close + 75 min, after the XSP fly's settlement read. On a
session day the refresh does no work from 60 minutes before the open (08:30) until close + 75 min
(the entry, market hours, the settlement read), so a start or restart inside that window
just waits. An incomplete day exits 0 with a warning (retried by the next 06:15 run);
KeepAlive restarts only real crashes, every 30 minutes, and those land in the quiet window
harmlessly.

    python -m scripts.install_xsp_backtest_refresh            # print the plist (default)
    python -m scripts.install_xsp_backtest_refresh --install  # write it and load it

Installing is SYSTEM MAINTENANCE's step, after merge and with the user's OK.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
from pathlib import Path

LABEL = "com.tradingsystem.xsp-backtest-refresh"
HOME = Path.home()
DEFAULTS = {
    "python": HOME / "Tradding-system" / ".venv" / "bin" / "python",
    "workdir": HOME / "Tradding-system-live" / "backend",
    "cache": HOME / "Tradding-system" / "backend" / "data_cache",
    "logs": HOME / "Library" / "Logs",
}


def build_plist(*, python: Path, workdir: Path, cache: Path, logs: Path) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(python), "-u", "-m", "scripts.refresh_xsp_backtest",
                             "--scheduled"],
        "WorkingDirectory": str(workdir),
        # The served data folder (what the live app reads); no DATABASE_URL on purpose:
        # the scripts default it to a throwaway file and never open a database.
        "EnvironmentVariables": {"HISTORY_CACHE_DIR": str(cache),
                                 "PYTHONDONTWRITEBYTECODE": "1"},
        "StartCalendarInterval": {"Hour": 6, "Minute": 15},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 1800,
        "StandardOutPath": str(logs / f"{LABEL}.log"),
        "StandardErrorPath": str(logs / f"{LABEL}.err.log"),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true",
                    help="write ~/Library/LaunchAgents/<label>.plist and load it")
    for key, default in DEFAULTS.items():
        ap.add_argument(f"--{key}", type=Path, default=default)
    a = ap.parse_args()
    plist = build_plist(python=a.python, workdir=a.workdir, cache=a.cache, logs=a.logs)
    if not a.install:
        print(plistlib.dumps(plist).decode())
        return
    path = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    path.write_bytes(plistlib.dumps(plist))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(path)], check=False,
                   capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
    print(f"installed and loaded {path}")


if __name__ == "__main__":
    main()
