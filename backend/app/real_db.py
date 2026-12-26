"""The two real databases, and who may open them (ADR-0029 section 3).

``trading.db`` and ``trading-live.db`` hold the real trading records. Only the live service
opens them: ``app.db.base`` refuses any other process as soon as it is imported, before a
database engine exists, so nothing (not even a -wal or -shm file) is created or changed.
Recognised by file name, whatever the folder: a copy needs another name.

Standard library only: the tests and the research scripts ask before importing the app.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

REAL_DATABASES = ("trading.db", "trading-live.db")
UNREADABLE = "a SQLite address that can't be read"


def real_database(url: str | None) -> str | None:
    """Which real database ``url`` opens, else None. The file name decides, after links are
    followed and ignoring letter case (macOS opens Trading-Live.db as the same file). A
    ``file:`` address is read the same way, a relative path from the current folder. A SQLite
    address that can't be parsed counts as real; an in-memory or empty one doesn't."""
    scheme, colon, rest = (url or "").strip().partition(":")
    if not colon or scheme.lower().split("+", 1)[0] != "sqlite":
        return None
    if rest in ("", "//", "///"):
        return None                                   # in memory
    if not rest.startswith("///"):
        return UNREADABLE                             # sqlite has no host part
    path = rest[3:].split("?", 1)[0]
    if path[:5].lower() == "file:":
        path = path[5:]
        if path.startswith("//"):                     # file://host/path
            path = "/" + path[2:].partition("/")[2]
    if path in ("", ":memory:"):
        return None
    for text in {path, unquote(path)}:                # sqlite decodes %2E in a file: address
        try:
            name = Path(text).resolve().name.casefold()
        except (OSError, RuntimeError, ValueError):   # a link loop, a NUL
            return UNREADABLE
        if name in REAL_DATABASES:
            return name
    return None


def refusal(url: str | None) -> str | None:
    """Why this process may not open ``url``, or None. ``TRADER_LOCK=off`` changes nothing."""
    from app.settings_file import LIVE_FLAG, is_live_service
    if is_live_service() or (name := real_database(url)) is None:
        return None
    return (f"REFUSED to open the real database ({name}): this process is not the live service "
            f"({LIVE_FLAG} is not set). Nothing was opened or changed. Use a copy under another "
            f"name.")
