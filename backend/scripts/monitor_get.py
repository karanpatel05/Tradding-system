"""Read one of the app's read-only routes with the monitor token (ADR-0023).

    cd backend && ../.venv/bin/python -m scripts.monitor_get /api/system/status
    cd backend && ../.venv/bin/python -m scripts.monitor_get "/api/strategies/xsp_iron_fly/pnl"

Prints only the response body. The token is read from its 0600 file and sent only as a
header: never printed, never an argument. Paths off the monitor list are refused here
before any request, and the app refuses them too. The app is reached on this Mac only
(``TS_APP_URL``, default http://127.0.0.1:8765).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from urllib.parse import urlsplit

from app.auth import session as app_login

_DAY = r"\d{4}-\d{2}-\d{2}"


def _pattern(template: str) -> re.Pattern:
    keys = "|".join(sorted(app_login.MONITOR_KEYS))
    out = re.escape(template).replace(r"\{key\}", f"(?:{keys})").replace(r"\{day\}", _DAY)
    return re.compile(out)


ALLOWED = [_pattern(t) for t in sorted(app_login.MONITOR_ROUTES)]


def allowed(path: str) -> bool:
    if not path.isprintable() or any(c.isspace() for c in path):
        return False                  # urlsplit would silently drop a newline or tab
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.fragment:
        return False
    return any(p.fullmatch(parts.path) for p in ALLOWED)


def _local(base: str) -> bool:
    host = urlsplit(base).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    path = args[0]
    if not allowed(path):
        print(f"Refused: {path} is not on the monitor's read-only list.", file=sys.stderr)
        return 2
    base = os.environ.get("TS_APP_URL", "http://127.0.0.1:8765")
    if not _local(base):
        print("Refused: the monitor token is only sent to this Mac (TS_APP_URL).",
              file=sys.stderr)
        return 2
    try:
        raw = app_login.read_private(app_login.secrets_dir() / app_login.MONITOR_TOKEN_FILE,
                                     limit=512)
    except app_login.UnsafeFile as exc:
        print(f"Monitor token file: {exc}", file=sys.stderr)
        return 1
    token = (raw or b"").strip().decode("ascii", "replace")
    if not token:
        print("No monitor token: run python -m scripts.install_monitor_token.",
              file=sys.stderr)
        return 1
    import httpx
    with httpx.Client(base_url=base, timeout=20, follow_redirects=False) as client:
        resp = client.get(path, headers={app_login.MONITOR_HEADER: token})
    body = resp.text
    try:
        body = json.dumps(resp.json(), indent=2, sort_keys=True)
    except ValueError:
        pass
    if resp.status_code >= 400:
        print(f"HTTP {resp.status_code}: {body}", file=sys.stderr)
        return 1
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
