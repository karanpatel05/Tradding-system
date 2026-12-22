"""The Alpaca account mode: paper (default) or live (real money). ADR spec:
architect-live-mode-build-spec.md (2026-12-21, the user's decision to go live).

* ``ALPACA_ACCOUNT_MODE`` = ``paper`` | ``live`` is read ONLY from the process environment
  (the LaunchAgent plist), never from ``backend/.env`` and never writable from an API
  route (``settings_file`` refuses it). Unset means paper: behaviour identical to before.
* The Alpaca host follows the mode (``expected_host``); every paper-only check asks
  ``is_expected_url`` instead of a hard-coded paper host.
* Live keys ``APCA_LIVE_API_KEY_ID`` / ``APCA_LIVE_API_SECRET_KEY`` are read only in live
  mode, from the process environment or ``backend/.env.live`` (created by the user, mode
  0600). They are never written, logged, returned or displayed: only "set / not set".
* ``startup_check`` (live mode) refuses to start the trader on any mismatch; the DB mode
  stamp (``app_meta``) keeps a live process off the paper database and the reverse.
"""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger("trading.account_mode")

ENV = "ALPACA_ACCOUNT_MODE"
PAPER, LIVE = "paper", "live"
HOSTS = {PAPER: "paper-api.alpaca.markets", LIVE: "api.alpaca.markets"}
LIVE_KEY_ID, LIVE_SECRET = "APCA_LIVE_API_KEY_ID", "APCA_LIVE_API_SECRET_KEY"
PROTECTED_KEYS = frozenset({ENV, LIVE_KEY_ID, LIVE_SECRET})   # never via the settings file
LIVE_FILE = ".env.live"
DEFAULT_LIVE_CAP = 1          # XSP flies / QQQ spreads a day in live mode unless raised
_BACKEND = Path(__file__).resolve().parents[2]

_live_keys_cache: tuple[str, str, str | None] | None = None


def mode() -> str:
    """``paper`` (unset), ``live``, or ``invalid`` for anything else (refused)."""
    raw = os.environ.get(ENV, "").strip().lower()
    if raw in ("", PAPER):
        return PAPER
    return LIVE if raw == LIVE else "invalid"


def is_live() -> bool:
    return mode() == LIVE


def label() -> str:
    """For journal lines and alerts: [LIVE] / [PAPER]."""
    return "[LIVE]" if is_live() else "[PAPER]"


def expected_host() -> str | None:
    return HOSTS.get(mode())


def is_expected_url(url: str) -> bool:
    """True only for https://<the mode's host> exactly: https, that host, no userinfo,
    default port (the same exact-host rule the paper lock always used)."""
    host = expected_host()
    if host is None:
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and u.hostname == host
            and u.username is None and u.password is None and port in (None, 443))


def live_base_url() -> str:
    return f"https://{HOSTS[LIVE]}"


# --- live keys --------------------------------------------------------------------------
def live_file_path() -> Path:
    """``backend/.env.live``: the service's checkout, else the repo's (``TS_REPO``)."""
    own = _BACKEND / LIVE_FILE
    repo = os.environ.get("TS_REPO", "").strip()
    if not own.exists() and repo:
        return Path(repo) / "backend" / LIVE_FILE
    return own


def reset() -> None:
    """Forget the cached live keys (tests; a restart re-reads them)."""
    global _live_keys_cache
    _live_keys_cache = None


def _read_live_file(path: Path) -> tuple[dict[str, str], str | None]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}, None
    if stat.S_IMODE(st.st_mode) & 0o077:
        return {}, f"{path.name} is readable by other users (chmod 600 it)"
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if key in (LIVE_KEY_ID, LIVE_SECRET):
            out[key] = value.strip().strip('"').strip("'")
    return out, None


def live_keys() -> tuple[str, str, str | None]:
    """(key id, secret, problem). Only meaningful in live mode; the values never leave
    this module except as request headers."""
    global _live_keys_cache
    if _live_keys_cache is None:
        env_id = os.environ.get(LIVE_KEY_ID, "").strip()
        env_secret = os.environ.get(LIVE_SECRET, "").strip()
        problem = None
        if not (env_id and env_secret):
            try:
                found, problem = _read_live_file(live_file_path())
            except OSError as exc:
                found, problem = {}, f"{LIVE_FILE} unreadable ({type(exc).__name__})"
            env_id = env_id or found.get(LIVE_KEY_ID, "")
            env_secret = env_secret or found.get(LIVE_SECRET, "")
        _live_keys_cache = (env_id, env_secret, problem)
    return _live_keys_cache


def live_keys_set() -> bool:
    key_id, secret, _ = live_keys()
    return bool(key_id and secret)


# --- quantity caps ----------------------------------------------------------------------
def strategy_cap(key: str) -> int | None:
    """The most units a strategy may trade a day: XSP_FLY_MAX_FLIES / QQQ_SPREAD_MAX_SPREADS
    when set, else 1 in live mode and no cap in paper."""
    from app.config import get_settings
    s = get_settings()
    configured = {"xsp_iron_fly": s.xsp_fly_max_flies,
                  "qqq_credit_spread": s.qqq_spread_max_spreads}.get(key)
    if configured is not None:
        return max(0, int(configured))
    return DEFAULT_LIVE_CAP if is_live() and key in ("xsp_iron_fly", "qqq_credit_spread") else None


def capped(key: str, quantity: int) -> int:
    cap = strategy_cap(key)
    return quantity if cap is None else min(int(quantity), cap)


# --- the database's mode stamp ------------------------------------------------------------
# Tables whose rows mean the database has trading history (an unstamped one with any of
# them can't be claimed by a live process: it is the paper database).
_HISTORY_TABLES = ("trades", "order_intents", "xsp_fly_sessions", "qqq_spread_sessions",
                   "strategy_fee_actuals", "fund_snapshots", "option_positions")


async def db_stamp_problem(engine) -> str | None:
    """Read-only, before any migration: None if this process may use the database in
    its mode; else why not. Paper accepts an unstamped database (today's trading.db);
    live accepts only a new, empty one or one stamped live."""
    from sqlalchemy import inspect, text
    m = mode()
    async with engine.connect() as conn:
        tables = set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
        stamp = None
        if "app_meta" in tables:
            stamp = (await conn.execute(text(
                "SELECT value FROM app_meta WHERE key = 'mode'"))).scalar()
        if stamp:
            return None if stamp == m else (
                f"the database is stamped {stamp!r} but {ENV} is {m!r}: a {m} process "
                f"never opens a {stamp} database")
        if m == PAPER:
            return None
        for table in _HISTORY_TABLES:
            if table in tables and (await conn.execute(
                    text(f"SELECT 1 FROM {table} LIMIT 1"))).first() is not None:
                return (f"the database has no mode stamp and holds trading history "
                        f"({table}): it is not a fresh live database (check DATABASE_URL)")
    return None


async def stamp_db(engine) -> None:
    """After the migrations: record this process's mode in a database that has none."""
    from sqlalchemy import text
    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE IF NOT EXISTS app_meta (key VARCHAR(32) PRIMARY KEY, value VARCHAR(32))"))
        exists = (await conn.execute(text(
            "SELECT value FROM app_meta WHERE key = 'mode'"))).scalar()
        if not exists:
            await conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('mode', :m)"),
                               {"m": mode()})


# --- the startup check ----------------------------------------------------------------------
async def startup_check(engine) -> str | None:
    """Before the trader starts (and each morning in live mode): None if it may trade,
    else the reason it must not (the caller makes the process an observer and alerts).
    Paper: only the database stamp (identical behaviour otherwise). Live: the mode, the
    keys, the base URL cross-check, GET /v2/account on the live host, options trading
    approval, and the stamp. The reason never contains a key."""
    m = mode()
    if m == "invalid":
        return f"{ENV} must be 'paper' or 'live' (got an unknown value): refusing to trade"
    if m == LIVE:
        why = await _live_checks()
        if why:
            return why
    try:
        return await db_stamp_problem(engine)
    except Exception as exc:  # noqa: BLE001 - an unreadable stamp must not be guessed
        return f"the database mode stamp could not be read ({type(exc).__name__})"


async def _live_checks() -> str | None:
    from app.config import get_settings
    key_id, secret, problem = live_keys()
    if problem:
        return f"live keys: {problem}"
    if not (key_id and secret):
        return (f"live mode needs {LIVE_KEY_ID} and {LIVE_SECRET} (backend/{LIVE_FILE}, "
                f"created by the user, or the process environment)")
    s = get_settings()
    if "apca_api_base_url" in s.model_fields_set and not is_expected_url(
            s.apca_api_base_url.strip().rstrip("/").removesuffix("/v2")):
        return ("APCA_API_BASE_URL is set to a non-live host: remove the APCA_API_BASE_URL "
                "line from backend/.env (live mode derives https://api.alpaca.markets)")
    from app.broker import alpaca_client as ac
    try:
        acct = await ac.request("GET", "/v2/account") or {}
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "status", None)
        return (f"GET /v2/account on the live host failed ({type(exc).__name__}"
                f"{f' {status}' if status else ''}): wrong keys for the live account?")
    if str(acct.get("status", "")).upper() not in ("ACTIVE", ""):
        return f"the live account is not active (status {acct.get('status')})"
    try:
        level = int(acct.get("options_trading_level") or acct.get("options_approved_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level < 3:
        return (f"the live account's options trading level is {level}: multi-leg spreads "
                f"need level 3")
    logger.warning("LIVE account check passed: options level %s, pattern_day_trader=%s, "
                   "equity %s", level, acct.get("pattern_day_trader"), acct.get("equity"))
    return None


async def daily_recheck(now_fn=None, sleep=None) -> None:
    """Live mode only: re-run the startup check each trading morning at 09:15 ET, before
    the day's first entry; a failure makes the process an observer (no writes) and
    alerts. Never raises."""
    import asyncio
    from datetime import datetime, time, timedelta
    from app.services import market
    if not is_live():
        return
    sleep = sleep or asyncio.sleep
    et = market.ET
    now_fn = now_fn or (lambda: datetime.now(et))
    while True:
        now = now_fn()
        target = datetime.combine(now.date(), time(9, 15), et)
        if now >= target:
            target += timedelta(days=1)
        await sleep(max(1.0, (target - now_fn()).total_seconds()))
        try:
            if market.regular_session_close(now_fn().date()) is None:
                continue
            from app.db.base import engine
            why = await startup_check(engine)
            if why:
                await refuse_trading(why)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Live account daily re-check failed to run")


async def refuse_trading(reason: str) -> None:
    """Make this process an observer (every write refused) and alert once."""
    from app.engine import trader_lock
    trader_lock.force_observer(f"live account check failed: {reason}")
    logger.error("TRADER REFUSED (%s mode): %s", mode(), reason)
    try:
        import asyncio
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"The trader did not start ({mode()} mode): {reason}",
            {"mode": mode()}), timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop this
        logger.exception("Account mode alert failed")
