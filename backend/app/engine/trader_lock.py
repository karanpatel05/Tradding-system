"""Single-trader lock: only one backend process per database may trade.

At startup the backend takes an exclusive, non-blocking ``fcntl.flock`` on a lock file
next to its sqlite database (``<db>.trader.lock``). If another live process already
holds it, this process runs as an OBSERVER: it starts no strategy workers, runs no
startup order/expiry actions, refuses every order path and every mutating request, and
``/health`` reports ``"trader": false`` with the reason. It still serves reads.

flock is released by the OS when the holding process exits (crash included), so a lock
FILE left behind never keeps a new process out; only a LIVE holder does.

Default state is trader: code that never ran the app lifespan (tests, scripts) keeps
today's behaviour. Unexpected lock errors (unwritable directory, …) fail open to trader
with an error log, so the lock can never stop the real service from trading by itself.
Non-sqlite databases (Postgres in Docker) skip the lock.

``TRADER_LOCK=off`` (read from the process environment only, never from backend/.env)
skips the lock; the test package sets it so per-test apps never collide."""
from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import time
from dataclasses import dataclass

logger = logging.getLogger("trading.trader_lock")

OPT_OUT_ENV = "TRADER_LOCK"
OBSERVER_DETAIL = "blocked: another backend holds the trader lock (observer mode)"
# Retry window at startup, so a restart that overlaps the old process's shutdown still
# takes the lock. Tests patch this.
ACQUIRE_WAIT_SECONDS = 5.0
ACQUIRE_STEP_SECONDS = 0.25


@dataclass
class _State:
    fd: int | None = None
    path: str | None = None
    observer: bool = False
    reason: str | None = None
    note: str | None = None
    failed: str | None = None        # the lock couldn't be taken and trading goes on


_state = _State()


def lock_path_for(database_url: str) -> str | None:
    """``<db>.trader.lock`` for a file-backed sqlite URL (real path, so every process on
    the same DB file locks the same file), else None."""
    from sqlalchemy.engine import make_url
    try:
        url = make_url(database_url)
    except Exception:  # noqa: BLE001 - an unparsable URL can't be file-backed sqlite
        return None
    if not url.get_backend_name().startswith("sqlite"):
        return None
    db = url.database
    if not db or db == ":memory:" or db.startswith("file:"):
        return None
    return os.path.realpath(db) + ".trader.lock"


def _holder(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return os.read(fd, 200).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _try_lock(path: str) -> tuple[int | None, str | None]:
    """(fd, None) when locked; (None, holder) when another process holds it.
    Any other OSError propagates."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)   # non-inheritable by default
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = _holder(fd)
        os.close(fd)
        return None, holder
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            holder = _holder(fd)
            os.close(fd)
            return None, holder
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()} since {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
    except OSError:
        pass  # the PID note is diagnostics only; the lock is what matters
    return fd, None


def opted_out() -> bool:
    """``TRADER_LOCK=off``: a deliberate opt-out (tests), not a failure."""
    return os.environ.get(OPT_OUT_ENV, "").strip().lower() in ("off", "0", "false", "no")


async def acquire(database_url: str) -> None:
    """Take the trader lock for this process, or enter observer mode. Never raises."""
    release()
    if opted_out():
        _state.note = f"trader lock disabled ({OPT_OUT_ENV}=off)"
        logger.warning("Single-trader lock disabled by %s=off", OPT_OUT_ENV)
        return
    path = lock_path_for(database_url)
    if path is None:
        _state.note = "trader lock skipped (database is not a sqlite file)"
        logger.info("Single-trader lock skipped: database is not a sqlite file")
        return
    deadline = time.monotonic() + ACQUIRE_WAIT_SECONDS
    while True:
        try:
            fd, holder = _try_lock(path)
        except OSError as exc:
            # Fail open: the lock is defense in depth and must never stop the real
            # service from trading on its own.
            _state.note = f"trader lock unavailable ({exc!r}); trading without it"
            _state.failed = f"the lock file {path} could not be taken ({type(exc).__name__})"
            logger.error("Single-trader lock could not be taken at %s: %r; continuing "
                         "as trader WITHOUT the lock", path, exc)
            return
        if fd is not None:
            _state.fd, _state.path = fd, path
            logger.info("Single-trader lock held: %s", path)
            return
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(ACQUIRE_STEP_SECONDS)
    _state.observer = True
    _state.path = path
    _state.reason = ("another backend holds the trader lock "
                     f"{path}{' (' + holder + ')' if holder else ''}; this process is an "
                     "observer: no strategy workers, no orders, read-only API")
    logger.error("OBSERVER MODE: %s", _state.reason)


def release() -> None:
    """Drop the lock (if held) and return to the default trader state."""
    global _state
    fd = _state.fd
    _state = _State()
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def force_observer(reason: str) -> None:
    """The account mode check failed (live mode, ``account_mode``): this process becomes
    an observer - every write refuses - and lets the lock go, so the database's rightful
    trader isn't blocked by a misconfigured process."""
    global _state
    fd = _state.fd
    _state = _State()
    _state.observer = True
    _state.forced = True
    _state.reason = f"{reason}; this process is an observer: no strategy workers, no orders"
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def detail() -> str:
    """What a refused write says: the account-mode refusal's own reason, else the lock's."""
    if _state.observer and getattr(_state, "forced", False):
        return f"blocked: {_state.reason}"
    return OBSERVER_DETAIL


def forced() -> bool:
    """The observer state came from the account mode check, not another backend."""
    return bool(_state.observer and getattr(_state, "forced", False))


def is_observer() -> bool:
    return _state.observer


def observer_reason() -> str | None:
    return _state.reason if _state.observer else None


def failure() -> str | None:
    """Why this process trades WITHOUT the lock (it fails open), or None. main.py sends
    it as an alert: a second backend would not be kept out."""
    return _state.failed


def health() -> dict:
    out = {"trader": not _state.observer}
    if _state.observer:
        out["trader_reason"] = _state.reason
    elif _state.note:
        out["trader_note"] = _state.note
    return out
