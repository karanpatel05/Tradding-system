"""Set, change or clear the app password (ADR-0023). The only way to do so: no route can.

    cd backend && ../.venv/bin/python -m scripts.set_password            # set or change
    cd backend && ../.venv/bin/python -m scripts.set_password --status   # is one set?
    cd backend && ../.venv/bin/python -m scripts.set_password --clear    # remove it

The password is typed twice at the terminal with no echo (never as an argument, never
from a pipe) and only its scrypt hash is stored, 0600, in
~/Library/Application Support/TradingSystem/app_password.json. Setting or changing it
logs every browser out, and takes effect at once (no restart). With no password, paper
mode is open to anyone who can reach the app and live mode refuses to start.
"""
from __future__ import annotations

import argparse
import getpass
import sys
import warnings

from app.auth import session as app_login


def _ask() -> str:
    if not sys.stdin.isatty():
        raise SystemExit("Run this in a terminal: the password is only read with no echo.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)   # never fall back to echo
        try:
            first = getpass.getpass("New app password: ")
            second = getpass.getpass("Again: ")
        except getpass.GetPassWarning:
            raise SystemExit("Can't turn off echo here; run this in a terminal.") from None
    if first != second:
        raise SystemExit("The two entries differ; nothing changed.")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="say whether one is set")
    group.add_argument("--clear", action="store_true", help="remove the password")
    args = parser.parse_args(argv)
    app_login.this_is_the_users_script()
    if args.status:
        state = app_login.password_state()
        print({"set": "A password is set.", "unset": "No password is set.",
               "invalid": "The password file is unusable: set the password again."}[state])
        return 0
    if args.clear:
        if input("Remove the app password? Paper becomes open, live refuses to start. "
                 "Type 'remove': ").strip() != "remove":
            print("Nothing changed.")
            return 1
        print("Removed." if app_login.clear_password() else "No password was set.")
        return 0
    password = _ask()
    try:
        app_login.set_password(password)
    except ValueError as exc:
        raise SystemExit(f"Not set: {exc}.") from None
    print("Password set. Every browser must log in again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
