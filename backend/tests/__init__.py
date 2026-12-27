"""Test-package guard: REFUSE to run against trading.db or trading-live.db.

A standalone module-runner invoked without DATABASE_URL falls through to the
production default and pollutes real records (it happened on 2026-07-15 —
fixture rows landed in trading.db and force-closed a live paper position).
Every test entrypoint imports this package, so the guard covers pytest and
`python -m tests.<module>` alike."""
import os
from pathlib import Path

from app.real_db import real_database
from tests._env_guard import env_problem
from tests._net_guard import install as _install_net_guard

# Before anything else is imported: no test reaches another machine (ADR-0029).
_install_net_guard()

_url = os.environ.get("DATABASE_URL", "")
if not _url or real_database(_url):
    raise RuntimeError(
        f"Refusing to run tests against {real_database(_url) or 'the default database'} — set DATABASE_URL to a "
        "throwaway sqlite file, e.g. DATABASE_URL=sqlite+aiosqlite:///./_t_x.db")

# REFUSE to run next to the real backend/.env (a symlink to it, or the main checkout's).
_problem = env_problem(Path(__file__).resolve().parents[1])
if _problem:
    raise RuntimeError(f"Refusing to run tests: {_problem}")

# Tests load no settings file at all and are never "the live service" (ADR-0008): a
# test that exercises a settings write opts in with monkeypatch (see conftest's
# ``settings_writer`` fixture).
os.environ.pop("TS_LIVE_SERVICE", None)
from tests._subprocess import is_private as _is_private  # noqa: E402

for _key in [k for k in os.environ if _is_private(k)]:      # live keys, account mode, proxies
    del os.environ[_key]
os.environ["APP_ENV_FILE"] = ""

# Tests never see real credentials (environment variables override backend/.env in
# pydantic-settings); only a test with the ``armed`` fixture can write to a fake Alpaca.
for _key in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "TT_PROVIDER_SECRET",
             "TT_REFRESH_TOKEN"):
    os.environ[_key] = ""
os.environ.pop("ENABLE_LIVE_ORDERS", None)      # the removed switch's leftover (ADR-0029)
# Test clients address the app as "testserver", "test" or "t"; the Host guard must accept them.
os.environ["ALLOWED_HOSTS"] = "testserver,test,t"
# Per-test apps share one scratch DB per run; never let them contend for the single-trader
# lock (tests/test_trader_lock.py turns it back on explicitly).
os.environ["TRADER_LOCK"] = "off"
