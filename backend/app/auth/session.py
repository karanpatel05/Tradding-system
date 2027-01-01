"""The app password login (ADR-0023).

* **The password** is set only with the CLI (``python -m scripts.set_password``). Only a
  scrypt hash is stored, in ``app_password.json`` in the secrets folder (0600, owned by
  this user). Its random ``epoch`` changes with every new password, which ends every
  session made under the old one.
* **When a login is needed:** once a password is set (any mode), and always in live mode.
  Paper mode with no password stays open (ADR-0001), with a warning.
* **Sessions** are random ids in an HttpOnly, SameSite=Strict cookie. Only their SHA-256
  is stored (``app_sessions``), so they survive a restart. A new id at every login; idle
  expiry 7 days, absolute 30 days.
* **Brute force:** a doubling delay per client key, capped at 30 s, never a lockout.
* **Tokens** for scripts, each a 0600 file in the secrets folder, compared in constant
  time and never logged: the refresher's (only ``GET /api/market/bars``) and the read-only
  monitor's (only the exact ``MONITOR_ROUTES``, rate-limited).

Nothing here logs or returns the password, its hash, a session id or a token.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import pwd
import secrets
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from app.qqq_keys import QQQ_BOTH, QQQ_KEYS

logger = logging.getLogger(__name__)

COOKIE = "ts_session"
IDLE_SECONDS = 7 * 24 * 3600
ABSOLUTE_SECONDS = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024

PASSWORD_FILE = "app_password.json"
MONITOR_TOKEN_FILE = "monitor.token"
REFRESHER_TOKEN_FILE = "refresher.token"
MONITOR_HEADER = "x-monitor-token"
REFRESHER_HEADER = "x-refresher-token"

# scrypt cost: ~100 ms and 32 MiB per check on this Mac.
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024


# Set by the login guard while it serves a request on the read-only monitor token
# (ADR-0023): code on those routes must not write any cache (the equity preview, the
# caps mirror) or create tables. Every other request leaves it False.
from contextvars import ContextVar  # noqa: E402

monitor_request: ContextVar[bool] = ContextVar("monitor_request", default=False)
# Caution: asyncio tasks started while it is set inherit it (e.g. a lazily started probe
# or stream runner). None of those reaches the guarded writers today; anything that
# could size or refresh in such a task must not rely on this flag being False.


def secrets_dir() -> Path:
    """``TS_SECRETS_DIR`` (tests), else ~/Library/Application Support/TradingSystem."""
    raw = os.environ.get("TS_SECRETS_DIR")
    if raw:
        return Path(raw)
    return Path.home() / "Library" / "Application Support" / "TradingSystem"


# --------------------------------------------------------------------------- files

class RealSecretsRefused(RuntimeError):
    """A test, a probe or any other code tried to write or remove the user's real password or
    tokens. Nothing was changed."""


_users_script = False


def this_is_the_users_script() -> None:
    """Called first by the scripts the user runs to set the password or a token, and by nothing
    else: only they may change the real files. The app itself never writes them."""
    global _users_script
    _users_script = True


def _real_dir() -> Path:
    """The user's real folder, whatever HOME or TS_SECRETS_DIR say."""
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        home = Path.home()
    return home / "Library" / "Application Support" / "TradingSystem"


def _is_real(folder: Path) -> bool:
    real = _real_dir()
    for p in (folder, *folder.parents):
        try:
            if os.path.samefile(p, real):            # also through a link, or in other letter case
                return True
        except OSError:
            pass
    here, there = (os.path.realpath(p).casefold() for p in (folder, real))
    return here == there or here.startswith(there + os.sep)


def _a_test_is_running() -> bool:
    """This process is pytest, or a running pytest started it. A pytest variable left over in a shell
    is not enough: that must never stop the user's own script. When it can't tell, it says no."""
    if "pytest" in sys.modules:
        return True
    if not {"PYTEST_CURRENT_TEST", "PYTEST_VERSION"} & set(os.environ):
        return False
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True,
                             errors="replace", timeout=10, check=True).stdout
        rows = {int(pid): (int(parent), command) for pid, parent, command in
                (line.split(None, 2) for line in out.splitlines() if len(line.split(None, 2)) == 3)}
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    pid, seen = os.getppid(), set()
    while pid in rows and pid not in seen:
        seen.add(pid)
        pid, command = rows[pid]
        if "pytest" in command:
            return True
    return False


def _refuse_strangers(path: Path) -> None:
    """On 2026-12-27 a test run without conftest.py replaced the live app's password: only conftest
    pointed the tests elsewhere. So the check is here, where the files are written."""
    if not _is_real(path.parent):
        return
    testing = _a_test_is_running()
    if testing or not _users_script:
        raise RealSecretsRefused(
            f"Refused: {'a test' if testing else 'this process'} tried to change {path.name} in the user's "
            f"real secrets folder. Nothing was changed. Set TS_SECRETS_DIR to a scratch folder; the real "
            f"password is only changed with: python -m scripts.set_password")


class UnsafeFile(Exception):
    """A secrets file that exists but must not be trusted (the message names no content)."""


def read_private(path: Path, limit: int = 4096) -> bytes | None:
    """The file's bytes; None when it doesn't exist. Raises UnsafeFile when it is a
    link, not a regular file, owned by someone else, readable by others or too big."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnsafeFile(f"{path.name}: can't open safely ({exc.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFile(f"{path.name}: not a regular file")
        if st.st_uid != os.getuid():
            raise UnsafeFile(f"{path.name}: not owned by this user")
        if st.st_mode & 0o077:
            raise UnsafeFile(f"{path.name}: others can read it (chmod 600)")
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            raise UnsafeFile(f"{path.name}: too large")
        return data
    finally:
        os.close(fd)


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data``, created 0600 (folder 0700). In the user's real
    folder only for the user's own scripts."""
    _refuse_strangers(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.error("App login: %s", message)


# --------------------------------------------------------------------------- password

@dataclass(frozen=True)
class _Record:
    n: int
    r: int
    p: int
    salt: bytes
    digest: bytes
    epoch: str


def _scrypt_memory(n: int, r: int, p: int) -> int:
    """scrypt's memory need, as OpenSSL counts it against ``maxmem`` (with headroom)."""
    return 128 * r * (n + p + 2)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=_SCRYPT_MAXMEM, dklen=32)


def _parse(raw: bytes) -> _Record:
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("scheme") != "scrypt":
        raise ValueError("unknown scheme")
    n, r, p = data["n"], data["r"], data["p"]
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (n, r, p)):
        raise ValueError("bad cost")
    # bounded, so a planted file can't make every login burn the CPU
    if not (2 ** 14 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4):
        raise ValueError("cost out of range")
    if n >= 2 ** (16 * r):                        # OpenSSL's own rule on N for this r
        raise ValueError("cost out of range for r")
    if _scrypt_memory(n, r, p) > _SCRYPT_MAXMEM:
        # hashlib would refuse it at every login (no one could log in, Kill included)
        raise ValueError("cost needs more memory than the check allows")
    salt = base64.b64decode(data["salt"], validate=True)
    digest = base64.b64decode(data["hash"], validate=True)
    epoch = data["epoch"]
    if len(salt) < 16 or len(digest) != 32 or not isinstance(epoch, str) or len(epoch) < 16:
        raise ValueError("bad fields")
    return _Record(n, r, p, salt, digest, epoch)


def _load() -> tuple[str, _Record | None]:
    """("unset" | "set" | "invalid", record). A file that is there but unusable is
    "invalid": a login is still required and nothing can pass it (fail closed)."""
    path = secrets_dir() / PASSWORD_FILE
    try:
        raw = read_private(path)
    except UnsafeFile as exc:
        _warn_once(f"the password file is not safe ({exc}); logins are refused")
        return "invalid", None
    if raw is None:
        return "unset", None
    try:
        return "set", _parse(raw)
    except (ValueError, KeyError, TypeError):
        _warn_once("the password file can't be read; set the password again with the CLI")
        return "invalid", None


def password_state() -> str:
    return _load()[0]


def password_is_set() -> bool:
    """Live mode's startup check (account_mode): only a usable password counts."""
    return password_state() == "set"


def current_epoch() -> str | None:
    state, rec = _load()
    return rec.epoch if state == "set" and rec else None


def set_password(password: str) -> None:
    """The CLI's only write. A new epoch ends every existing session."""
    if _scrypt_memory(_SCRYPT_N, _SCRYPT_R, _SCRYPT_P) > _SCRYPT_MAXMEM:
        raise ValueError("the scrypt cost needs more memory than a login may use")
    if not isinstance(password, str) or not (
            MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH):
        raise ValueError(f"the password must be {MIN_PASSWORD_LENGTH} to "
                         f"{MAX_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    record = {
        "scheme": "scrypt", "n": _SCRYPT_N, "r": _SCRYPT_R, "p": _SCRYPT_P,
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(_scrypt(password, salt, _SCRYPT_N, _SCRYPT_R,
                                         _SCRYPT_P)).decode(),
        "epoch": secrets.token_hex(16),
    }
    write_private(secrets_dir() / PASSWORD_FILE, json.dumps(record).encode())
    _session_cache.clear()


def clear_password() -> bool:
    """The CLI's ``--clear``: back to no password (paper open; live refuses)."""
    _refuse_strangers(secrets_dir() / PASSWORD_FILE)
    _session_cache.clear()
    try:
        (secrets_dir() / PASSWORD_FILE).unlink()
        return True
    except FileNotFoundError:
        return False


def _verify(record: _Record, password: str) -> bool:
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    got = _scrypt(password, record.salt, record.n, record.r, record.p)
    return hmac.compare_digest(got, record.digest)


async def verify_password(password: str) -> str | None:
    """The epoch when ``password`` is right, else None (scrypt runs off the loop)."""
    state, record = _load()
    if state != "set" or record is None or not isinstance(password, str):
        return None
    ok = await asyncio.to_thread(_verify, record, password)
    return record.epoch if ok else None


def auth_required() -> bool:
    """A login is needed: a password file exists (even an unusable one), or live mode."""
    if password_state() != "unset":
        return True
    from app.broker import account_mode
    return account_mode.is_live()


# --------------------------------------------------------------------------- sessions

def _hash_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()


@dataclass
class SessionInfo:
    expires_at: float


class SessionStoreBusy(Exception):
    """The session table couldn't be read (e.g. a long write lock) and nothing is cached:
    the caller answers 503 (retry), never 401 (which would send the user to log in)."""


# id hash -> (epoch, created_at, last_seen, read_at): spares a DB read per request.
# read_at is the last SUCCESSFUL read: a busy DB never makes an old entry look fresh.
_session_cache: dict[str, tuple[str, float, float, float]] = {}
_CACHE_SECONDS = 10.0
_TOUCH_SECONDS = 60.0
# While the session table can't be read, a session is still admitted on its last good
# read for at most this long (then 503: retry), and the DB is not retried for
# _BUSY_RETRY_SECONDS (so each request doesn't wait out the DB's busy timeout).
_FALLBACK_SECONDS = 120.0
_BUSY_RETRY_SECONDS = 5.0
_db_busy_until = 0.0
# Sessions whose logout couldn't reach the DB (id hash -> when): refused here meanwhile.
# Only a session this process knew (cached) is added, so anonymous logouts can't grow it;
# entries older than the absolute expiry are pruned. The browser keeps its cookie on that
# 503 and retries, so the row is deleted once the DB answers.
_revoked: dict[str, float] = {}
# Sessions deleted a moment ago (id hash -> when): a read that raced the delete can't
# re-cache them. Kept for _ENDED_SECONDS.
_ended: dict[str, float] = {}
_ENDED_SECONDS = 60.0
# A failed logout's row is deleted by a background retry (and on the next good read),
# so it never depends on the browser retrying.
_FLUSH_RETRY_SECONDS = 5.0
_FLUSH_GIVE_UP_SECONDS = 3600.0
_flush_task: asyncio.Task | None = None
# Deletes running now (id hash -> how many): refused while they run, whoever asked.
_deleting: dict[str, int] = {}
_sleep = asyncio.sleep                  # the retry's pause (a test hook)


_table_ready = False


async def _ensure_table() -> None:
    """Create ``app_sessions`` if missing: an observer (e.g. live mode refused at startup)
    runs no migrations, and its status must still be readable after a login."""
    global _table_ready
    if _table_ready:
        return
    from app.db.base import engine
    from app.db.models import AppSession
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: AppSession.__table__.create(c, checkfirst=True))
    _table_ready = True


def _expiry(created: float, last_seen: float) -> float:
    return min(created + ABSOLUTE_SECONDS, last_seen + IDLE_SECONDS)


async def create_session(epoch: str, replaces: str | None = None) -> tuple[str, float]:
    """A fresh session id (rotated at every login) and its expiry. ``replaces`` (the
    browser's old cookie) is deleted, so an id planted before login is worthless."""
    from sqlalchemy import delete, or_

    from app.db.base import SessionLocal
    from app.db.models import AppSession

    await _ensure_table()
    session_id = secrets.token_urlsafe(32)
    now = time.time()
    async with SessionLocal() as db:
        if replaces:
            await db.execute(delete(AppSession).where(AppSession.id_hash == _hash_id(replaces)))
        await db.execute(delete(AppSession).where(or_(
            AppSession.epoch != epoch,
            AppSession.created_at < now - ABSOLUTE_SECONDS,
            AppSession.last_seen < now - IDLE_SECONDS)))
        db.add(AppSession(id_hash=_hash_id(session_id), epoch=epoch,
                          created_at=now, last_seen=now))
        await db.commit()
    if replaces:
        _session_cache.pop(_hash_id(replaces), None)
    _session_cache[_hash_id(session_id)] = (epoch, now, now, now)   # a good "read"
    return session_id, _expiry(now, now)


async def validate_session(session_id: str | None) -> SessionInfo | None:
    """The session's expiry when the id is current (this password, not expired)."""
    if not session_id or len(session_id) > 256:
        return None
    epoch = current_epoch()
    if epoch is None:
        return None
    global _db_busy_until
    key = _hash_id(session_id)
    if key in _revoked or key in _deleting:
        return None
    if key in _ended:
        _session_cache.pop(key, None)      # a read that straddled the delete re-cached it
        return None
    now = time.time()
    cached = _session_cache.get(key)
    usable = cached is not None and now - cached[3] < _FALLBACK_SECONDS
    if cached and now - cached[3] < _CACHE_SECONDS:
        s_epoch, created, last_seen, _ = cached
    elif now < _db_busy_until:                      # the DB was busy a moment ago
        if not usable:
            raise SessionStoreBusy()
        s_epoch, created, last_seen, _ = cached
    else:
        try:
            row = await _read_session(key)
        except Exception:  # noqa: BLE001 - a locked or failing DB must not block Kill
            now = time.time()                     # the read itself may have been slow
            _db_busy_until = now + _BUSY_RETRY_SECONDS
            usable = cached is not None and now - cached[3] < _FALLBACK_SECONDS
            if not usable:
                logger.warning("App session check: the session table can't be read")
                raise SessionStoreBusy() from None
            logger.warning("App session check: the session table can't be read; using "
                           "this session's last good read (%.0f s old)", now - cached[3])
            s_epoch, created, last_seen, _ = cached
        else:
            if _revoked:
                _schedule_flush()          # the DB answers again: finish failed logouts
                                           # (in the background: never delay a request)
            if row is None or key in _ended or key in _revoked or key in _deleting:
                _session_cache.pop(key, None)    # (or logged out while this read ran)
                return None
            s_epoch, created, last_seen = row
            if (s_epoch == epoch and now - last_seen > _TOUCH_SECONDS
                    and now < _expiry(created, last_seen)):
                if await _touch(key, now):
                    last_seen = now
            _session_cache[key] = (s_epoch, created, last_seen, now)
    if s_epoch != epoch or now >= _expiry(created, last_seen):
        return None
    return SessionInfo(expires_at=_expiry(created, last_seen))


async def _read_session(key: str) -> tuple[str, float, float] | None:
    from app.db.base import SessionLocal
    from app.db.models import AppSession
    await _ensure_table()
    async with SessionLocal() as db:
        row = await db.get(AppSession, key)
        return None if row is None else (row.epoch, row.created_at, row.last_seen)


async def _touch(key: str, now: float) -> bool:
    """Best effort: record the session's use (idle expiry). A busy DB only skips it."""
    from sqlalchemy import update

    from app.db.base import SessionLocal
    from app.db.models import AppSession
    try:
        async with SessionLocal() as db:
            await db.execute(update(AppSession).where(AppSession.id_hash == key)
                             .values(last_seen=now))
            await db.commit()
        return True
    except Exception:  # noqa: BLE001
        logger.warning("App session check: couldn't record the session's use (DB busy)")
        return False


async def _delete_rows(keys: list[str]) -> int:
    """Delete these sessions' rows; returns how many existed."""
    from sqlalchemy import delete

    from app.db.base import SessionLocal
    from app.db.models import AppSession
    await _ensure_table()
    async with SessionLocal() as db:
        result = await db.execute(delete(AppSession).where(AppSession.id_hash.in_(keys)))
        await db.commit()
        return int(result.rowcount or 0)


def _prune_ended(now: float) -> None:
    """Drop entries older than _ENDED_SECONDS (the dict is in time order: from the front),
    and any cache entry a straddling read left for them."""
    for key in list(_ended):
        if now - _ended[key] <= _ENDED_SECONDS:
            break
        _ended.pop(key, None)
        _session_cache.pop(key, None)


def _mark_ended(keys: list[str]) -> None:
    now = time.time()
    _prune_ended(now)
    for key in keys:
        _revoked.pop(key, None)
        _ended.pop(key, None)              # re-insert at the end: keeps the time order
        _ended[key] = now
        _session_cache.pop(key, None)      # a read that raced the delete re-cached it


async def flush_revoked() -> bool:
    """Delete the rows of logouts that couldn't reach the DB. True when none is left."""
    keys = list(_revoked)
    if not keys:
        return True
    for key in keys:
        _deleting[key] = _deleting.get(key, 0) + 1
    try:
        await _delete_rows(keys)
    except Exception:  # noqa: BLE001
        return False
    finally:
        for key in keys:
            _done_deleting(key)
    _mark_ended(keys)
    logger.info("App logout: finished %d logout(s) the DB was too busy for", len(keys))
    return True


def _done_deleting(key: str) -> None:
    left = _deleting.get(key, 0) - 1
    if left > 0:
        _deleting[key] = left
    else:
        _deleting.pop(key, None)


def _schedule_flush() -> None:
    global _flush_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    # A task stranded in another (closed) loop never runs: start a new one here.
    if (_flush_task is not None and not _flush_task.done()
            and _flush_task.get_loop() is loop):
        return

    async def run() -> None:
        started = time.monotonic()
        while _revoked and time.monotonic() - started < _FLUSH_GIVE_UP_SECONDS:
            if await flush_revoked():
                return
            await _sleep(_FLUSH_RETRY_SECONDS)
        if _revoked:
            logger.error("App logout: %d session row(s) still not deleted after an hour",
                         len(_revoked))
    _flush_task = loop.create_task(run())


async def delete_session(session_id: str | None) -> None:
    """End a session. It is refused at once and for the whole delete (a racing read can't
    re-cache it). If the DB delete fails this raises (the caller answers 503); a session
    this process knew, or one already waiting for its delete, stays refused and a
    background retry deletes its row once the DB answers.

    Known limit: a restart while the DB is still locked (or before the retry ran) loses
    the in-process list, so that session's row can outlive the logout until it expires."""
    if not session_id or len(session_id) > 256:
        return
    key = _hash_id(session_id)
    known = _session_cache.pop(key, None) is not None or key in _revoked
    _deleting[key] = _deleting.get(key, 0) + 1
    try:
        existed = await _delete_rows([key])
    except BaseException:
        if known:
            now = time.time()
            for old in [k for k, t in _revoked.items() if now - t > ABSOLUTE_SECONDS]:
                _revoked.pop(old, None)
            _revoked.setdefault(key, now)      # never un-revoke or re-date a pending one
            _schedule_flush()
        raise
    finally:
        _done_deleting(key)
    if known or existed:
        _mark_ended([key])
    else:
        _revoked.pop(key, None)


# --------------------------------------------------------------------------- client key

def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key == name:
            return value.decode("latin-1")
    return None


def _is_loopback(addr: str) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def request_scheme(scope) -> str:
    """http or https: X-Forwarded-Proto only from the local proxy (loopback peer), as
    uvicorn's --forwarded-allow-ips does; anyone else gets the connection's own."""
    web = {"ws": "http", "wss": "https"}
    scheme = web.get(scope.get("scheme", "http"), scope.get("scheme", "http"))
    peer = (scope.get("client") or ("", 0))[0]
    if _is_loopback(peer):
        proto = _header(scope, b"x-forwarded-proto")
        if proto and proto.split(",")[0].strip().lower() in ("http", "https"):
            return proto.split(",")[0].strip().lower()
    return scheme


def client_key(scope) -> str:
    """The peer address, or, only when the peer is the local proxy (com.tradingsystem.wifi
    on 127.0.0.1), the last X-Forwarded-For entry: the one the proxy appended. With
    several XFF headers that is the LAST header's rightmost entry (earlier headers and
    entries are the client's own). uvicorn (--forwarded-allow-ips 127.0.0.1) already
    rewrites ``scope["client"]`` for a single header; this covers the rest."""
    peer = (scope.get("client") or ("", 0))[0] or "unknown"
    if _is_loopback(peer):
        values = [v.decode("latin-1") for k, v in scope.get("headers") or []
                  if k == b"x-forwarded-for"]
        if values:
            last = values[-1].split(",")[-1].strip()
            if last:
                return last[:64]
    return peer[:64]


# --------------------------------------------------------------------------- backoff

@dataclass
class _Failures:
    count: int
    until: float
    last: float


_failures: dict[str, _Failures] = {}
_inflight: set[str] = set()
_FORGET_SECONDS = 15 * 60
_MAX_DELAY = 30.0
_ALERT_AT = 5
_MAX_KEYS = 10_000
_alert_tasks: set[asyncio.Task] = set()


def retry_after(key: str) -> float:
    """Seconds this client key must wait before its next attempt (0: go ahead)."""
    if key in _inflight:
        return 1.0
    entry = _failures.get(key)
    if entry is None:
        return 0.0
    now = time.monotonic()
    if now - entry.last > _FORGET_SECONDS:
        _failures.pop(key, None)
        return 0.0
    return max(0.0, entry.until - now)


def begin_attempt(key: str) -> None:
    _inflight.add(key)


def end_attempt(key: str, ok: bool) -> int:
    """Record the result; returns the key's failure count (0 after a success)."""
    _inflight.discard(key)
    if ok:
        _failures.pop(key, None)
        return 0
    now = time.monotonic()
    entry = _failures.get(key)
    if entry is None or now - entry.last > _FORGET_SECONDS:
        entry = _Failures(0, now, now)
    entry.count += 1
    entry.last = now
    entry.until = now + min(_MAX_DELAY, 2.0 ** (entry.count - 1))
    _failures[key] = entry
    if len(_failures) > _MAX_KEYS:
        for stale in sorted(_failures, key=lambda k: _failures[k].last)[: _MAX_KEYS // 10]:
            _failures.pop(stale, None)
    if entry.count == _ALERT_AT or (entry.count > _ALERT_AT and entry.count % 20 == 0):
        _alert_failures(key, entry.count)
    return entry.count


def _alert_failures(key: str, count: int) -> None:
    async def _send() -> None:
        try:
            from app.services.alerts import send_alert
            await asyncio.wait_for(send_alert(
                "login_failures", f"{count} failed app logins in a row from {key}. "
                "Logins from other addresses are not delayed.", {"client": key}), timeout=10)
        except Exception:  # noqa: BLE001
            logger.exception("Login failure alert failed")
    try:
        task = asyncio.get_running_loop().create_task(_send())
    except RuntimeError:
        return
    _alert_tasks.add(task)
    task.add_done_callback(_alert_tasks.discard)


# --------------------------------------------------------------------------- tokens

def _read_token(name: str) -> bytes | None:
    try:
        raw = read_private(secrets_dir() / name, limit=512)
    except UnsafeFile as exc:
        _warn_once(f"the {name} file is not safe ({exc}); that token is refused")
        return None
    if raw is None:
        return None
    token = raw.strip()
    return token if len(token) >= 32 else None


def token_matches(name: str, presented: str | None) -> bool:
    if not presented:
        return False
    expected = _read_token(name)
    if expected is None:
        return False
    return hmac.compare_digest(expected, presented.strip().encode("latin-1", "replace"))


def install_token(name: str, *, rotate: bool = False) -> bool:
    """Create the token file (installers). Returns True when a new token was written."""
    path = secrets_dir() / name
    if not rotate and _read_token(name) is not None:
        return False
    write_private(path, (secrets.token_urlsafe(32) + "\n").encode())
    return True


# The read-only monitor token's exact (GET, route template) list (ADR-0023 as amended by
# #177). ``{key}`` must be one of MONITOR_KEYS. Every entry is shown read-only by
# tests/test_app_login.py. ``/api/market/overview`` is on the ADR's list but left off: it
# fills the weekly-change cache and schedules the weekly candle refresh (not read-only).
MONITOR_KEYS = frozenset({"xsp_iron_fly", *QQQ_KEYS, QQQ_BOTH})
MONITOR_ROUTES = frozenset({
    "/api/positions",
    "/api/account",
    "/api/account/activities",
    "/api/orders/latency",
    "/api/system/status",
    "/api/market/quotes",
    "/api/market/status",
    "/api/journal/day/{day}",
    "/api/strategies",
    "/api/strategies/live-positions",
    "/api/strategies/{key}",
    "/api/strategies/{key}/record",
    "/api/strategies/{key}/performance",
    "/api/strategies/{key}/performance/paper",
    "/api/strategies/{key}/pnl",
    "/api/strategies/{key}/position",
    "/api/strategies/{key}/positions",
    "/api/strategies/{key}/risk",
    "/api/strategies/xsp_iron_fly/sessions",
    "/api/strategies/qqq_credit_spread/sessions",
    "/api/strategies/qqq_range_edge/sessions",
    # display-only reads (the PM, 12-23); their cache writes are skipped for the monitor
    # (monitor_request). The cap PUT stays refused.
    "/api/allocation",
    "/api/strategies/{key}/cap",
    "/api/strategies/{key}/cap/history",
    "/api/orders/today",     # the PM, 12-23: served from the ledger cache (see _cached_history)
})
REFRESHER_ROUTES = frozenset({"/api/market/bars"})

MONITOR_RATE = 120              # requests per rolling minute, for the token as a whole
_monitor_hits: collections.deque[float] = collections.deque()


def monitor_rate_wait() -> float:
    """0 when the monitor may make this request (and counts it), else seconds to wait."""
    now = time.monotonic()
    while _monitor_hits and now - _monitor_hits[0] >= 60:
        _monitor_hits.popleft()
    if len(_monitor_hits) >= MONITOR_RATE:
        return max(1.0, 60 - (now - _monitor_hits[0]))
    _monitor_hits.append(now)
    return 0.0


def reset_state() -> None:
    """Tests: forget every in-memory counter and cache."""
    global _table_ready
    _table_ready = False
    global _db_busy_until
    global _flush_task
    _session_cache.clear()
    _revoked.clear()
    _ended.clear()
    _deleting.clear()
    if _flush_task is not None and not _flush_task.done():
        _flush_task.cancel()
    _flush_task = None
    _db_busy_until = 0.0
    _failures.clear()
    _inflight.clear()
    _monitor_hits.clear()
    _warned.clear()
