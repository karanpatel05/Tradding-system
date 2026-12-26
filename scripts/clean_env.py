#!/usr/bin/env python3
"""Remove settings the app no longer uses from backend/.env. YOU run this, no session does.

    python3 scripts/clean_env.py check  /path/to/backend/.env    look only, changes nothing
    python3 scripts/clean_env.py apply  /path/to/backend/.env    back up, then remove them
    python3 scripts/clean_env.py undo   /path/to/backend/.env    put the removed lines back

It removes only the settings in NAMES, plus the comment lines directly above them when
those comments belong to nothing else. Every other line stays byte for byte. It prints
setting names and counts, never a value or a comment's text. It never opens .env.live.

``apply`` first writes a private (0600) backup, which holds the same credentials as the
file itself. Running it again does nothing. ``undo`` puts back only the lines that the
last ``apply`` removed, so anything saved since (a new Tastytrade token) is kept.
The app reads the file when it starts, so a change counts from its next restart.
"""
from __future__ import annotations

import contextlib
import difflib
import fcntl
import hashlib
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

NAMES = ("APP_SECRET_KEY", "TT_ACCOUNT_NUMBER", "ENVIRONMENT", "SCAN_INTERVAL_SECONDS",
         "MAX_STRATEGIES", "XSP_FLY_SETTLEMENT_TRUEUP_SINCE")
BACKUPS = Path.home() / "Library" / "Application Support" / "TradingSystem" / "backups"
BACKUP_PREFIX = "env-before-cleanup-"
LOCK_NAME = ".env.lock"                     # the same name in backend/app/settings_file.py
TMP_PREFIX = ".env.tswrite."               # settings_file.py removes a crashed run's copy
LOCK_WAIT = 5.0
DEFAULT_MAX_STRATEGIES = 5                  # config.py's default once the line is gone

_SETTING = re.compile(rb"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)", re.S)
_COMMENTED_SETTING = re.compile(rb"\s*#+\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=")


class Refused(Exception):
    """A plain sentence for the user. Never holds a value."""


# --- reading and writing the file ----------------------------------------------------------
def _read(path: Path, what: str = "The settings file") -> tuple[bytes, os.stat_result]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Refused(f"{what} does not exist: {path}") from None
    except OSError:
        raise Refused(f"{what} can't be opened, or it is a link: {path}. "
                      "Use the path of the real file.") from None
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise Refused(f"{what} is not a regular file: {path}")
        if st.st_uid != os.getuid():
            raise Refused(f"{what} belongs to another user: {path}")
        if st.st_nlink != 1:
            raise Refused(f"{what} has another hard link: {path}")
        return fh.read(), st


def _write(path: Path, content: bytes, before: os.stat_result) -> None:
    """Atomic, 0600, and only if nobody changed the file since it was read."""
    fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=".tmp", dir=path.parent)   # 0600
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        now = os.lstat(path)
        if (now.st_ino, now.st_size, now.st_mtime_ns) != (
                before.st_ino, before.st_size, before.st_mtime_ns):
            raise Refused("The settings file changed while this was running. "
                          "Nothing was changed: run it again.")
        os.replace(tmp, path)
        tmp = None
        _sync_dir(path.parent)
    finally:
        if tmp is not None:
            os.unlink(tmp)


def _sync_dir(folder: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def _locked(path: Path):
    """The app's settings writer takes the same lock, so a save can't collide with this."""
    fd = os.open(path.parent / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refused("The app is saving a setting right now. "
                                  "Nothing was changed: run it again.") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


# --- what goes and what stays --------------------------------------------------------------
def _name(line: bytes) -> str | None:
    m = _SETTING.match(line)
    return m.group(1).decode() if m else None


def _comment(line: bytes) -> bool:
    return line.lstrip().startswith(b"#")


def _split(data: bytes) -> list[bytes]:
    lines = data.splitlines(keepends=True)
    for line in lines:
        m = _SETTING.match(line)
        if m is None:
            continue
        value = re.sub(rb"\\.", b"", m.group(2).strip())       # an escaped quote doesn't close it
        if value[:1] in (b"'", b'"') and value.count(value[:1]) < 2:
            raise Refused(f"The value of {m.group(1).decode()} seems to run over several "
                          "lines, so lines can't be removed safely. Nothing was changed.")
    return lines


def plan(lines: list[bytes]) -> list[bool]:
    """True for each line that goes: the settings in NAMES, and the comments directly
    above a group of settings that all go. A commented-out other setting always stays."""
    goes = [_name(ln) in NAMES for ln in lines]
    i = 0
    while i < len(lines):
        if not _comment(lines[i]):
            i += 1
            continue
        start = i
        while i < len(lines) and _comment(lines[i]):
            i += 1
        first = i
        while i < len(lines) and _name(lines[i]) is not None:
            i += 1
        if i > first and all(goes[first:i]):
            for c in range(start, first):
                m = _COMMENTED_SETTING.match(lines[c])
                goes[c] = m is None or m.group(1).decode() in NAMES
    return goes


def _comments_left(lines: list[bytes], goes: list[bool]) -> int:
    """Comments directly above a setting that goes, kept because they may also describe
    the setting after it (or are another setting, commented out)."""
    left = 0
    for i, line in enumerate(lines):
        if goes[i] and _name(line) and i and _comment(lines[i - 1]) and not goes[i - 1]:
            j = i
            while j and _comment(lines[j - 1]) and not goes[j - 1]:
                j, left = j - 1, left + 1
    return left


def _found(lines: list[bytes]) -> list[str]:
    present = {_name(ln) for ln in lines}
    return [n for n in NAMES if n in present]


def _cards_change(lines: list[bytes]) -> str | None:
    """Would removing MAX_STRATEGIES change how many "Coming soon" cards there are?"""
    raw = None
    for line in lines:
        m = _SETTING.match(line)
        if m and m.group(1) == b"MAX_STRATEGIES":
            raw = m.group(2)
    if raw is None:
        return None
    try:
        now = int(raw.split(b"#")[0].strip().strip(b"'\"").strip())
    except ValueError:
        return "can't tell (its value isn't a plain number)"
    # registry.py makes one card for each number from 2 up to, not including, the setting.
    return "yes" if max(0, now - 2) != max(0, DEFAULT_MAX_STRATEGIES - 2) else "no"


# --- backups -------------------------------------------------------------------------------
def _backup_prefix(path: Path) -> str:
    """Names the .env a backup came from, so undo never uses another file's lines."""
    return f"{BACKUP_PREFIX}{hashlib.sha256(os.fsencode(path)).hexdigest()[:8]}-"


def _backup(source: Path, data: bytes) -> Path:
    BACKUPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = BACKUPS / f"{_backup_prefix(source)}{datetime.now():%Y%m%d-%H%M%S-%f}.bak"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if _read(path, "The backup")[0] != data:
        raise Refused(f"The backup did not read back correctly: {path}. Nothing was changed.")
    _sync_dir(BACKUPS)
    return path


def _latest_backup(source: Path) -> Path:
    found = sorted(BACKUPS.glob(f"{_backup_prefix(source)}*.bak"))
    if not found:
        raise Refused("There is no backup of this file from this script, so there is "
                      "nothing to undo.")
    return found[-1]


# --- the three commands --------------------------------------------------------------------
def check(path: Path) -> None:
    data, st = _read(path)
    lines = _split(data)
    goes, found = plan(lines), _found(lines)
    print(f"File: {path}")
    print(f"Private to you: {'yes' if stat.S_IMODE(st.st_mode) & 0o077 == 0 else 'NO'} "
          f"(mode {stat.S_IMODE(st.st_mode):04o}; apply makes it 0600)")
    for n in NAMES:
        print(f"  {n}: {'would be removed' if n in found else 'not in the file'}")
    print(f"Comment lines that would go with them: "
          f"{sum(1 for g, ln in zip(goes, lines) if g and _comment(ln))}")
    left = _comments_left(lines, goes)
    if left:
        print(f"Comment lines above them that stay, because another setting follows: {left}")
    cards = _cards_change(lines)
    if cards is not None:
        print(f"Removing MAX_STRATEGIES changes the number of placeholder cards: {cards}")
    print("Settings that stay: " + (", ".join(sorted(
        {n for g, ln in zip(goes, lines) if not g and (n := _name(ln))})) or "none"))
    print("Nothing was changed.")


def apply(path: Path) -> None:
    with _locked(path):
        data, st = _read(path)
        lines = _split(data)
        found = _found(lines)
        if not found:
            print("Already clean: none of these settings is in the file. Nothing was changed.")
            return
        kept = b"".join(ln for g, ln in zip(plan(lines), lines) if not g)
        backup = _backup(path, data)
        _write(path, kept, st)
    print("Removed: " + ", ".join(found))
    print(f"Backup (private, holds your credentials): {backup}")
    print("It counts from the app's next restart. To put the lines back, run undo.")


def undo(path: Path) -> None:
    with _locked(path):
        backup = _latest_backup(path)
        old = _split(_read(backup, "The backup")[0])
        data, st = _read(path)
        now = _split(data)
        present = set(_found(now))
        goes = plan(old)
        back = [g and _name(ln) is not None and _name(ln) not in present
                for g, ln in zip(goes, old)]
        # A comment goes back when any setting of the group under it does.
        for i in range(len(old)):
            if goes[i] and _comment(old[i]):
                j = i
                while j < len(old) and _comment(old[j]):
                    j += 1
                while j < len(old) and _name(old[j]) is not None and not back[i]:
                    back[i] = back[j]
                    j += 1
        names = [n for n in NAMES if any(b and _name(ln) == n for b, ln in zip(back, old))]
        if not names:
            print("Nothing to put back: the removed settings are in the file. "
                  "Nothing was changed.")
            return
        _write(path, _merge(old, goes, back, now), st)
    print("Put back: " + ", ".join(names))
    print(f"From: {backup}")
    print("It counts from the app's next restart.")


def _merge(old: list[bytes], goes: list[bool], back: list[bool], now: list[bytes]) -> bytes:
    """``now`` with the ``back`` lines of ``old`` put in where they were, judged by the
    lines around them (by setting name, so a changed value still counts as the same line)."""
    def key(line: bytes):
        return _name(line) or line.strip()
    kept = [ln for g, ln in zip(goes, old) if not g]
    place = {}
    for a, b, size in difflib.SequenceMatcher(None, [key(x) for x in kept],
                                              [key(x) for x in now], False).get_matching_blocks():
        for k in range(size):
            place[a + k] = b + k
    at: dict[int, list[bytes]] = {}
    seen = 0
    for line, g, b in zip(old, goes, back):
        if not g:
            seen += 1
        elif b:
            before = next((place[k] for k in range(seen, len(kept)) if k in place), len(now))
            at.setdefault(before, []).append(line)
    out: list[bytes] = []
    for i in range(len(now) + 1):
        out += at.get(i, [])
        if i < len(now):
            out.append(now[i])
    for i, line in enumerate(out[:-1]):              # a last line without a line ending
        if not line.endswith((b"\n", b"\r")):
            out[i] = line + b"\n"
    return b"".join(out)


def main(argv: list[str]) -> int:
    commands = {"check": check, "apply": apply, "undo": undo}
    if len(argv) != 2 or argv[0] not in commands:
        print(__doc__)
        return 2
    path = Path(argv[1]).expanduser()
    try:
        if path.name != ".env":
            raise Refused("This script only works on a file named .env.")
        commands[argv[0]](Path(os.path.realpath(path.parent)) / path.name)
        return 0
    except Refused as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"Stopped: {type(exc).__name__} ({exc.strerror}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
