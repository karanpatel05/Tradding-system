"""No test can reach another machine (ADR-0029).

An audit hook sees every socket connection and name lookup Python makes in this process,
and it can't be removed once added, so no fixture or monkeypatch can undo it. A blocked
attempt raises, and is recorded: conftest fails the test that made it.

Two things it can't see, and what covers them:
* uvloop opens connections outside Python's socket module: it is made unimportable here;
* subprocesses: they start unarmed, so they can't write to Alpaca
  (tests/test_order_arming.py).
"""
from __future__ import annotations

import sys

LOCAL = {"localhost", "::1", "", "0.0.0.0", "::", "testserver", "test"}
attempts: list[str] = []


class NetworkBlocked(OSError):
    """A test tried to reach another machine."""


def _name(host) -> str:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return "" if host is None else str(host).lower().split("%", 1)[0]


def is_local(host) -> bool:
    host = _name(host)
    return host in LOCAL or host.startswith("127.") or host.startswith("::ffff:127.")


def _hook(event: str, args) -> None:
    if event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if not isinstance(address, tuple):       # a unix socket path
            return
        host = address[0]
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        host = args[0]
    else:
        return
    if not is_local(host):
        attempts.append(f"{event} {_name(host)}")
        raise NetworkBlocked(f"tests may not reach another machine: {event} {_name(host)}")


def install() -> None:
    if getattr(sys, "_ts_net_guard", False):
        return
    sys._ts_net_guard = True
    sys.modules["uvloop"] = None                 # `import uvloop` now fails
    sys.addaudithook(_hook)
