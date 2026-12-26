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
  (0600 for a new file) and every line it isn't changing, byte for byte. It refuses
  (``SettingsFileProblem``, nothing written) when the file has gone missing, so a save
  doesn't replace lost settings with a file of one line, and when the file changed
  while it was saving. "Gone missing" is a symlink to nothing (the live tree's layout)
  or a file this process has seen; a plain file lost while the app was down can't be
  told from a first-time setup, and is created. An in-place write only when the target is a bind-mounted single
  file (the hosted Linux stack), where ``os.replace`` fails with EBUSY/EXDEV; it puts
  the old content back if that write fails. On macOS (the live service) there is no
  such fallback: a save is atomic or it fails. Saves are serialized within the process
  and, through the ``.env.lock`` file beside it, with ``scripts/clean_env.py``.
* ``clean_leftovers()``: a crash mid-save can leave a ``.env.tswrite.*.tmp`` copy (0600); the
  live service removes it at startup and before each save.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger("trading.settings_file")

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


class SettingsFileProblem(Exception):
    """The settings file itself isn't safe to save to right now (missing, or changed by
    something else mid-save). Nothing was written. The message names no value."""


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


_LINE_KEY = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _render(data: bytes, updates: dict[str, str]) -> bytes:
    """``data`` with each key's value set; every other byte is kept. A key that is there
    more than once is changed on its LAST line, the one the settings reader uses.
    Works line by line: a ``KEY=`` line inside another key's multi-line quoted value
    would be taken for the setting. The app writes only single-line values."""
    lines = data.splitlines(keepends=True)          # \n, \r and \r\n, as dotenv splits
    for key, val in updates.items():
        found = re.compile(rb"\s*(?:export\s+)?" + key.encode() + rb"\s*=")
        at = [(i, m) for i, ln in enumerate(lines) if (m := found.match(ln))]
        if at:
            i, m = at[-1]
            ending = lines[i][len(lines[i].rstrip(b"\r\n")):]
            lines[i] = m.group(0) + val.encode() + ending
            continue
        eol = b"\r\n" if any(ln.endswith(b"\r\n") for ln in lines) else b"\n"
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            lines[-1] += eol
        lines.append(f"{key}={val}".encode() + eol)
    return b"".join(lines)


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


def _known_file() -> set[str]:
    path = env_path()
    return {os.path.realpath(path)} if path is not None and path.is_file() else set()


# The settings files this process has seen: one that existed and is now gone was lost,
# not "never created". (Config imports this module as it loads the settings.)
_seen: set[str] = _known_file()


def _read(target: str) -> tuple[bytes, os.stat_result]:
    with open(target, "rb") as fh:
        return fh.read(), os.fstat(fh.fileno())


def _same(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_ino, b.st_size, b.st_mtime_ns)


def write_env(updates: dict[str, str]) -> None:
    """Upsert ``KEY=value`` lines. Raises ``SettingsReadOnly`` unless writes are
    allowed, ``ValueError`` for a key or value that isn't a plain one-line token, and
    ``SettingsFileProblem`` when the file is missing or changed mid-save; nothing is
    written then."""
    _check(updates)
    path = env_path()                   # resolved once for the gate and the write
    ok, why = writes_allowed(path)
    if not ok:
        raise SettingsReadOnly(why)
    target = os.path.realpath(path)
    directory = os.path.dirname(target) or "."
    with _lock, _file_lock(directory):
        _remove_leftovers(directory)
        try:
            current, before = _read(target)
            mode = stat.S_IMODE(before.st_mode)
        except FileNotFoundError:
            if path.is_symlink() or target in _seen:
                raise SettingsFileProblem(
                    f"The settings file is missing ({target}). Nothing was saved: a new "
                    "file would hold only this change and lose every other setting. "
                    "Restore the file, or for a first-time setup create an empty one "
                    "(chmod 600), then save again.") from None
            current, before, mode = b"", None, 0o600      # a first-time setup
        content = _render(current, updates)
        fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX, dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, mode)
            _check_unchanged(target, before)
            if before is not None and _in_place_allowed() and os.path.ismount(target):
                _write_in_place(target, content, current)
            else:
                try:
                    os.replace(tmp, target)
                    tmp = None
                    _fsync_dir(directory)
                except OSError as exc:
                    if (exc.errno not in (errno.EBUSY, errno.EXDEV) or before is None
                            or not _in_place_allowed()):
                        raise
                    _write_in_place(target, content, current)
            _seen.add(target)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def _in_place_allowed() -> bool:
    """Only the hosted Linux stack mounts the settings file on its own."""
    return sys.platform.startswith("linux")


LOCK_NAME = ".env.lock"             # the same name in scripts/clean_env.py
_LOCK_WAIT = 0.5                    # s: saves run on the event loop, so never wait long


@contextlib.contextmanager
def _file_lock(directory: str):
    """An advisory lock between this writer and scripts/clean_env.py. The empty lock file
    stays: deleting it would let two holders lock different files."""
    fd = os.open(os.path.join(directory, LOCK_NAME),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + _LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SettingsFileProblem(
                        "The settings file is being changed by another program. Nothing was "
                        "saved: try again in a moment.") from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)                    # releases the lock


def _check_unchanged(target: str, before: os.stat_result | None) -> None:
    """Someone else's edit since we read the file must not be overwritten."""
    try:
        now = os.stat(target)
    except FileNotFoundError:
        now = None
    if (now is None) != (before is None) or (now is not None and not _same(now, before)):
        raise SettingsFileProblem("The settings file changed while it was being saved. "
                                  "Nothing was saved: try again.")


# --- leftovers of a crashed save -----------------------------------------------------------
# A prefix only this writer (and scripts/clean_env.py) uses, so the cleanup can never
# take a copy someone made by hand, like .env.original.tmp.
_TMP_PREFIX, _TMP_SUFFIX = ".env.tswrite.", ".tmp"
_TMP_NAME = re.compile(r"\.env\.tswrite\.[a-z0-9_]{8}\.tmp")     # tempfile's 8 characters
_LEFTOVER_AGE = 60.0


def _remove_leftovers(directory: str) -> int:
    """Delete this writer's own old temp files (full copies of the settings). Never
    raises: a file that can't be removed is only logged."""
    removed = 0
    try:
        entries = [e for e in os.scandir(directory) if _TMP_NAME.fullmatch(e.name)]
    except OSError:
        return 0
    for e in entries:
        try:
            if (e.is_file(follow_symlinks=False)
                    and time.time() - e.stat(follow_symlinks=False).st_mtime > _LEFTOVER_AGE):
                os.unlink(e.path)
                removed += 1
        except OSError as exc:
            logger.warning("A leftover settings copy could not be removed: %s (%s)", e.path,
                           type(exc).__name__)
    if removed:
        logger.warning("Removed %d leftover settings copies from an interrupted save", removed)
    return removed


def clean_leftovers() -> int:
    """At startup: only the process that may write the file touches its folder."""
    path = env_path()
    if path is None or not writes_allowed(path)[0]:
        return 0
    with _lock:
        return _remove_leftovers(os.path.dirname(os.path.realpath(path)) or ".")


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


def _overwrite(target: str, content: bytes) -> None:
    with open(target, "r+b") as fh:
        fh.write(content)
        fh.truncate(len(content))
        fh.flush()
        os.fsync(fh.fileno())


def _write_in_place(target: str, content: bytes, old: bytes) -> None:
    """A single-file bind mount can't be replaced: rewrite it in place (keeps its mode,
    owner and inode) and read it back. If that fails, put ``old`` back. Not atomic: a
    process killed midway can still leave it cut short, unlike the replace above."""
    try:
        _overwrite(target, content)
        if _read(target)[0] != content:
            raise OSError(errno.EIO, "the settings file did not read back as written")
    except BaseException:
        try:
            _overwrite(target, old)
        except OSError:
            logger.error("The settings file could not be restored after a failed save")
        raise
