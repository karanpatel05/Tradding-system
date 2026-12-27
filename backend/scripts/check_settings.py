"""Say which lines of the settings file the app can't use, before it is restarted on them.

    python -m scripts.check_settings            # backend/.env, or APP_ENV_FILE

Run it with the live service's own file: a fresh checkout has no backend/.env of its own. It
prints which file it read and how many settings lines that has; check both. Otherwise only
setting names and line numbers, never a value. Changes nothing, opens no database and sends
nothing. Not checked: whether the database address, the broker address and the keys are the right ones.
The app checks those itself when it starts, and refuses to trade if they are wrong.

Exit code: 0 when every line can be used, 1 when not, 2 when nothing was checked."""
from __future__ import annotations

import sys


def main() -> int:
    """Whatever goes wrong, only the kind of error is printed: its message or a traceback could
    quote a line of the file."""
    try:
        return _check()
    except BaseException as exc:  # noqa: BLE001 - a library's panic is not an Exception
        print(f"THE CHECK FAILED ({type(exc).__name__}). Nothing is known about the file.")
        return 2


def _check() -> int:
    import scripts._unused_db  # noqa: F401  (first: this script opens no database)
    from app.broker import account_mode
    from app.config import get_settings
    from app.settings_file import env_path
    path = env_path()
    if path is None or not path.is_file():
        where = "APP_ENV_FILE is empty" if path is None else f"looked for {path.resolve()}"
        print(f"NO SETTINGS FILE FOUND ({where}). Nothing was checked.")
        return 2
    s = get_settings()
    print(f"File: {path.resolve()}")
    if (why := s.unreadable()):
        print(f"NOT USABLE: {why}. The app would start as a read-only observer: nothing trades "
              f"and Kill doesn't work.")
        return 1
    print(f"Settings lines read: {_lines_read(path)}")
    print("Not checked here: the database address, the broker address and the keys.")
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


def _lines_read(path) -> int:
    import io
    from dotenv.parser import parse_stream
    text = path.read_bytes().decode("utf-8")
    return sum(1 for b in parse_stream(io.StringIO(text)) if b.key and b.value is not None)


if __name__ == "__main__":
    sys.exit(main())
