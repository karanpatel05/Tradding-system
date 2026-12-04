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
import stat
import tempfile
import threading
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent      # backend/
ENV_VAR = "APP_ENV_FILE"
LIVE_FLAG = "TS_LIVE_SERVICE"
READ_ONLY_DETAIL = ("Settings are read-only in this process (not the live service). "
                    "Change them on the live service.")

_lock = threading.Lock()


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


def writes_allowed() -> tuple[bool, str]:
    if os.environ.get(LIVE_FLAG) != "1":
        return False, f"not the live service ({LIVE_FLAG} is not set)"
    from app.engine import trader_lock
    if trader_lock.is_observer():
        return False, "this process is a read-only observer (another backend holds the trader lock)"
    if env_path() is None:
        return False, f"no settings file ({ENV_VAR} is empty)"
    return True, ""


def health() -> dict:
    ok, why = writes_allowed()
    return {"settings_writable": ok, **({} if ok else {"settings_reason": why})}


def _render(text: str, updates: dict[str, str]) -> str:
    lines = text.splitlines()
    for key, val in updates.items():
        if "\n" in key or "\n" in str(val) or "=" in key:
            raise ValueError(f"invalid settings line for {key!r}")
        row = f"{key}={val}"
        for i, ln in enumerate(lines):
            if ln.startswith(f"{key}="):
                lines[i] = row
                break
        else:
            lines.append(row)
    return "\n".join(lines) + "\n"


def write_env(updates: dict[str, str]) -> None:
    """Upsert ``KEY=value`` lines. Raises ``SettingsReadOnly`` unless writes are
    allowed; nothing is written then."""
    ok, why = writes_allowed()
    if not ok:
        raise SettingsReadOnly(why)
    target = os.path.realpath(env_path())
    with _lock:
        try:
            current = Path(target).read_text()
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            current, mode = "", 0o600
        content = _render(current, updates)
        directory = os.path.dirname(target) or "."
        fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w") as fh:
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
                except OSError as exc:
                    if exc.errno not in (errno.EBUSY, errno.EXDEV):
                        raise
                    _write_in_place(target, content)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def _write_in_place(target: str, content: str) -> None:
    """A single-file bind mount can't be replaced: rewrite it in place (keeps its mode,
    owner and inode; not atomic, but fsynced)."""
    with open(target, "r+") as fh:
        fh.write(content)
        fh.truncate(len(content.encode()))
        fh.flush()
        os.fsync(fh.fileno())
