"""Say which lines of the settings file the app can't use, before it is restarted on them.

    python -m scripts.check_settings            # backend/.env, or APP_ENV_FILE

Prints setting names and line numbers, never a value. Changes nothing, opens no database and
sends nothing. Exit code: 0 when every line can be used, 1 when
not, 2 when the check itself failed."""
from __future__ import annotations

import sys


def main() -> int:
    """Whatever goes wrong, only the kind of error is printed: its message or a traceback could
    quote a line of the file."""
    try:
        return _check()
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        print(f"THE CHECK FAILED ({type(exc).__name__}). Nothing is known about the file.")
        return 2


def _check() -> int:
    import scripts._unused_db  # noqa: F401  (first: this script opens no database)
    from app.broker import account_mode
    from app.config import get_settings
    s = get_settings()
    if (why := s.unreadable()):
        print(f"NOT USABLE: {why}. The app would start as a read-only observer: nothing trades "
              f"and Kill doesn't work.")
        return 1
    bad = account_mode.bad_settings_text()
    if not s.enable_live_orders:
        bad.append("ENABLE_LIVE_ORDERS (removed switch: delete the whole line)")
    if not bad:
        print("OK: every settings line can be used.")
        return 0
    print("These lines can't be used:")
    for item in bad:
        print(f"  - {item}")
    blocked = account_mode.entries_blocked_text()
    if not s.enable_live_orders:
        print("No new QQQ or XSP entries would be opened.")
    else:
        print(blocked if blocked else "They block no trading.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
