"""Is a DATABASE_URL one of the app's real databases? For the tests and research scripts,
which must refuse them. Standard library only: it runs before any app import."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

REAL_DATABASES = ("trading.db", "trading-live.db")


def real_database(url: str) -> str | None:
    """The real database's name when ``url`` points at one, else None. Ignores letter case
    (macOS opens Trading-Live.db as the same file), follows links, and errs on refusing: a
    URL that merely contains one of the names counts."""
    url = unquote(url or "")
    path = url.split("?", 1)[0].partition(":///")[2]
    target = Path(path).resolve().name if path else ""
    for name in REAL_DATABASES:
        if name in url.casefold() or target.casefold() == name:
            return name
    return None
