"""No test can open a network connection or look up a name (ADR-0029), this machine included:
a local proxy could carry a request out, and the live service itself listens on 127.0.0.1.

An audit hook sees every socket connection and name lookup Python makes in this process,
and it can't be removed once added, so no fixture or monkeypatch can undo it. A blocked
attempt raises, and is recorded: conftest fails the test that made it.

Two things it can't see, and what covers them:
* uvloop opens connections outside Python's socket module: it is made unimportable here;
* subprocesses: tests start them only through tests/_subprocess.py, which installs this
  block in the child first and removes the live flag, the live keys, the account mode and any
  proxy from its environment.
"""
from __future__ import annotations

import sys

attempts: list[str] = []


class NetworkBlocked(OSError):
    """A test tried to use the network."""


def _name(host) -> str:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return "" if host is None else str(host).lower().split("%", 1)[0]


def _hook(event: str, args) -> None:
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1]
        if address is None:                      # an already connected socket
            return
        host = address[0] if isinstance(address, tuple) else address    # a unix socket path
    elif event == "socket.getnameinfo":
        host = args[0][0] if isinstance(args[0], tuple) else args[0]
    elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host = args[0]
    else:
        return
    attempts.append(f"{event} {_name(host)}")
    raise NetworkBlocked(f"tests may not use the network: {event} {_name(host)}")


def install() -> None:
    if getattr(sys, "_ts_net_guard", False):
        return
    sys._ts_net_guard = True
    sys.modules["uvloop"] = None                 # `import uvloop` now fails
    sys.addaudithook(_hook)
