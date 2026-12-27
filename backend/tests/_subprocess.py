"""The one way a test starts a Python process (tests/test_order_arming.py checks that).

Every child installs the network block (tests/_net_guard.py) before its own code runs, and
nothing that could make it the live service, hand it a real key or send it through a proxy is
passed on."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
MADE_UP = {"APCA_API_KEY_ID": "", "APCA_API_SECRET_KEY": "", "TT_PROVIDER_SECRET": "",
           "TT_REFRESH_TOKEN": "", "APP_ENV_FILE": "", "ENABLE_LIVE_ORDERS": "false"}


# Loaded from its file: importing the ``tests`` package would change the child's environment.
_BLOCK = f"""
import importlib.util as _u, sys as _s
_spec = _u.spec_from_file_location("_ts_net_guard_module", {str(BACKEND / "tests" / "_net_guard.py")!r})
_s.modules["_ts_net_guard_module"] = _m = _u.module_from_spec(_spec)
_spec.loader.exec_module(_m)
_m.install()
del _u, _s, _spec, _m
"""


def is_private(name: str) -> bool:
    """A variable no test process may see or pass on."""
    up = name.upper()
    return (up in ("TS_LIVE_SERVICE", "ALPACA_ACCOUNT_MODE", "TS_REPO") or up.endswith("_PROXY")
            or up.startswith(("APCA_LIVE_", "TS_RELEASE_")))


def child_env(drop: tuple[str, ...] = (), **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not is_private(k) and k not in drop}
    return {**env, **MADE_UP, **extra}


def run_python(code: str, *args: str, drop: tuple[str, ...] = (), timeout: float = 120,
               **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", _BLOCK + code, *args], cwd=BACKEND,
                          env=child_env(drop, **extra), capture_output=True, text=True,
                          timeout=timeout)


def start_python(code: str, *args: str, out, drop: tuple[str, ...] = (),
                 **extra: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", _BLOCK + code, *args], cwd=BACKEND,
                            env=child_env(drop, **extra), stdout=out, stderr=out)
