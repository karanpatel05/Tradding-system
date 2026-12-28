"""Create (or rotate) the read-only monitor token (ADR-0023).

    cd backend && ../.venv/bin/python -m scripts.install_monitor_token           # create if missing
    cd backend && ../.venv/bin/python -m scripts.install_monitor_token --rotate  # replace it

The token is written 0600 to ~/Library/Application Support/TradingSystem/monitor.token
and never printed. The running app reads it from there (no restart needed); checks use it
through ``python -m scripts.monitor_get PATH``, which only allows the read-only routes.
"""
from __future__ import annotations

import argparse
import sys

from app.auth import session as app_login


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rotate", action="store_true", help="replace an existing token")
    args = parser.parse_args(argv)
    app_login.this_is_the_users_script()
    path = app_login.secrets_dir() / app_login.MONITOR_TOKEN_FILE
    if app_login.install_token(app_login.MONITOR_TOKEN_FILE, rotate=args.rotate):
        print(f"Monitor token written to {path} (0600).")
    else:
        print(f"A monitor token already exists at {path}; --rotate replaces it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
