"""The one owner of the settings file (``.env``): where it is, and who may write it.

ADR-0008. Any backend started from the main checkout used to load and rewrite the real
``backend/.env``, the live service's, through the routing switch and the Tastytrade
credential save. The #42 trader lock is keyed by database, so it can't tell a preview
(on its own scratch DB) from the live service, and the live worktree's ``.env`` is a
symlink to the same file. So writes are allowed only in a process the live launcher
marked: ``TS_LIVE_SERVICE=1`` in the PROCESS environment (never read from ``.env``),
and never in an observer.

* ``env_path()``: ``APP_ENV_FILE`` from the process environment. Set and non-empty:
  absolute, or relative to the ``backend/`` directory (never the working directory).
  Set and empty: no file. Unset: ``backend/.env``. ``config.Settings`` reads the same
  path, so reader and writer can never point at different files.
* ``writes_allowed()``: (True, "") or (False, reason).
* ``write_env(updates)``: the only writer of the settings file. Atomic replace of the
  file the path resolves to (through a symlink, never onto it), keeping its mode
  (0600 for a new file); an in-place write when the target is a bind-mounted single
  file (the hosted stack), where ``os.replace`` fails with EBUSY/EXDEV. Saves are
  serialized within the process.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import tempfile
import threading
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent      # backend/
ENV_VAR = "APP_ENV_FILE"
LIVE_FLAG = "TS_LIVE_SERVICE"
READ_ONLY_DETAIL = ("Settings are read-only in this process (not the live service). "
                    "Change them on the live service.")

def is_live_service() -> bool:
    """The process the live launcher started (``TS_LIVE_SERVICE=1`` in the process
    environment). The one reader of that flag; also used by ``account_mode``."""
    return os.environ.get(LIVE_FLAG) == "1"


_lock = threading.Lock()
# A settings line is KEY=value on ONE line: keys are env-var names, values a plain token
# (OAuth secrets/tokens are base64url/JWT-like; routing is true/false). Anything else,
# notably \r or any control character, could split into a second line that dotenv
# reads (e.g. "tok\rENABLE_LIVE_ORDERS=true"), so it is refused.
_KEY = re.compile(r"[A-Z][A-Z0-9_]*")
_VALUE = re.compile(r"[A-Za-z0-9._~+/=:-]*")


class SettingsReadOnly(Exception):
    """This process may not write the settings file."""


def env_path() -> Path | None:
    raw = os.environ.get(ENV_VAR)
    if raw is None:
        return BACKEND_DIR / ".env"
    raw = raw.strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else BACKEND_DIR / path


_UNSET = object()


def writes_allowed(path=_UNSET) -> tuple[bool, str]:
    if path is _UNSET:
        path = env_path()
    if os.environ.get(LIVE_FLAG) != "1":
        return False, f"not the live service ({LIVE_FLAG} is not set)"
    from app.engine import trader_lock
    if trader_lock.is_observer():
        if trader_lock.forced():
            return False, "this process is a read-only observer (the account mode check failed)"
        return False, "this process is a read-only observer (another backend holds the trader lock)"
    if path is None:
        return False, f"no settings file ({ENV_VAR} is empty)"
    return True, ""


def health() -> dict:
    ok, why = writes_allowed()
    return {"settings_writable": ok, **({} if ok else {"settings_reason": why})}


def _check(updates: dict[str, str]) -> None:
    from app.broker.account_mode import PROTECTED_KEYS
    for key, val in updates.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError(f"invalid settings key {key!r}")
        if (key.upper() in PROTECTED_KEYS or key.upper().startswith("APCA_LIVE_")
                or key.upper() == "TS_SECRETS_DIR"):     # where the app password lives
            # The account mode and the live keys: the process environment and the user's
            # own backend/.env.live only, never the settings file (any mode, any route).
            raise ValueError(f"{key} can't be set here")
        if not isinstance(val, str) or not _VALUE.fullmatch(val):
            raise ValueError(f"invalid characters in the value for {key}: only letters, "
                             f"digits and . _ ~ + / = : - are allowed")


def _render(text: str, updates: dict[str, str]) -> str:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for key, val in updates.items():
        row = f"{key}={val}"
        for i, ln in enumerate(lines):
            if ln.startswith(f"{key}="):
                lines[i] = row
                break
        else:
            lines.append(row)
    return "\n".join(lines) + "\n"


_LINE_KEY = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def unparsable_keys(keys: set[str] | frozenset[str]) -> list[str]:
    """Which of ``keys`` are in the settings file but can't be read (e.g. a quote inside a
    value, from a hand edit: the settings reader skips such a line silently). Names only;
    a value is never returned or logged."""
    import io
    import logging

    from dotenv import dotenv_values
    path = env_path()
    if path is None or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    found: list[str] = []
    # Line by line: a valid multi-line quoted value would be flagged too. Fine for these
    # keys (single-line tokens); the caller only asks when a key failed to load.
    quiet = logging.getLogger("dotenv.main")
    mute = _MuteDotenv()                # its warning names only a line number
    quiet.addFilter(mute)
    try:
        for line in text.splitlines():
            m = _LINE_KEY.match(line)
            if m and m.group(1) in keys and m.group(1) not in found:
                if m.group(1) not in dotenv_values(stream=io.StringIO(line + "\n")):
                    found.append(m.group(1))
    finally:
        quiet.removeFilter(mute)
    return found


class _MuteDotenv:
    """A logging filter: drop dotenv's parse warnings during our own probe parse only."""

    def filter(self, record) -> bool:   # noqa: A003 - logging's protocol
        return False


def write_env(updates: dict[str, str]) -> None:
    """Upsert ``KEY=value`` lines. Raises ``SettingsReadOnly`` unless writes are
    allowed, ``ValueError`` for a key or value that isn't a plain one-line token;
    nothing is written then."""
    _check(updates)
    path = env_path()                   # resolved once for the gate and the write
    ok, why = writes_allowed(path)
    if not ok:
        raise SettingsReadOnly(why)
    target = os.path.realpath(path)
    with _lock:
        try:
            current = Path(target).read_text(encoding="utf-8")
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            current, mode = "", 0o600
        content = _render(current, updates)
        directory = os.path.dirname(target) or "."
        fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, mode)
            if os.path.exists(target) and os.path.ismount(target):
                _write_in_place(target, content)
            else:
                try:
                    os.replace(tmp, target)
                    tmp = None
                    _fsync_dir(directory)
                except OSError as exc:
                    if exc.errno not in (errno.EBUSY, errno.EXDEV):
                        raise
                    _write_in_place(target, content)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def _fsync_dir(directory: str) -> None:
    """Make the rename durable (best effort)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_in_place(target: str, content: str) -> None:
    """A single-file bind mount can't be replaced: rewrite it in place (keeps its mode,
    owner and inode; not atomic, but fsynced)."""
    with open(target, "r+", encoding="utf-8", newline="") as fh:
        fh.write(content)
        fh.truncate(len(content.encode()))
        fh.flush()
        os.fsync(fh.fileno())
