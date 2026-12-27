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

import inspect
import logging
import os
import stat
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("trading.account_mode")


class Passing(str):
    """A reason from the startup check that can clear by itself (no network, a timeout, a
    busy Alpaca or database): startup retries it (``engine.startup_retry``). A plain ``str``
    is a real refusal. The kind travels with the value, never read back from its words."""


class Brief(Passing):
    """A passing reason that isn't the network (a locked database, a crash in the check, an
    account Alpaca is updating): retried for a few minutes, then refused, so a fault that
    never clears ends with a readable dashboard and its reason, not a dark service."""


ENV = "ALPACA_ACCOUNT_MODE"
PAPER, LIVE = "paper", "live"
HOSTS = {PAPER: "paper-api.alpaca.markets", LIVE: "api.alpaca.markets"}
LIVE_KEY_ID, LIVE_SECRET = "APCA_LIVE_API_KEY_ID", "APCA_LIVE_API_SECRET_KEY"
PROTECTED_KEYS = frozenset({ENV, LIVE_KEY_ID, LIVE_SECRET})   # never via the settings file
LIVE_FILE = ".env.live"
DEFAULT_LIVE_CAP = 1          # XSP flies / QQQ spreads a day in live mode unless raised
_BACKEND = Path(__file__).resolve().parents[2]

_live_keys_cache: tuple[str, str, str | None] | None = None
_account_pin: str | None = None      # the live account the startup check validated (hash)


def _fingerprint(acct: dict) -> str | None:
    """A one-way fingerprint of the account (never the number itself in memory dumps,
    logs or the database): sha256 of its id and number."""
    import hashlib
    ident = f"{acct.get('id') or ''}|{acct.get('account_number') or ''}"
    return None if ident == "|" else hashlib.sha256(ident.encode()).hexdigest()[:32]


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


def account_label() -> str:
    """For user-facing text: "Alpaca paper" (unchanged) or "Alpaca LIVE"."""
    return "Alpaca LIVE" if is_live() else "Alpaca paper"


def account_of_session(strategy_key: str, row: dict | None) -> str:
    """The account a stored trading day ran on: "paper" or "live". QQQ keeps it in the
    session's ``data["account"]`` (stamped from mode() when do_entry first runs on the
    pending day), XSP in ``reconciliation["account"]`` (stamped in create_session).
    A day without it reads as paper: every day before the stamp, and also a QQQ row that
    never reached do_entry (e.g. one created by a recovery path), so don't rely on this
    alone for a live day that may not have entered."""
    row = row or {}
    where = row.get("reconciliation") if strategy_key == "xsp_iron_fly" else row.get("data")
    value = (where or {}).get("account") if isinstance(where, dict) else None
    return value if value in (PAPER, LIVE) else PAPER


def live_text(text: str) -> str:
    """A fixed description in the account's words: unchanged in paper; "Alpaca paper" /
    "Alpaca PAPER" become "Alpaca LIVE" in live mode."""
    if not is_live():
        return text
    return text.replace("Alpaca PAPER", "Alpaca LIVE").replace("Alpaca paper", "Alpaca LIVE")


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
    """Forget the cached live keys and the account pin (tests; a restart re-reads them)."""
    global _live_keys_cache, _account_pin
    _live_keys_cache = None
    _account_pin = None


def _read_live_file(path: Path) -> tuple[dict[str, str], str | None]:
    """The user's own key file: a regular file (no symlink followed), owned by this user,
    0600, read from the same descriptor that was checked. Never raises."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"{path.name} can't be opened ({type(exc).__name__}; a symlink is refused)"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return {}, f"{path.name} is not a regular file"
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return {}, f"{path.name} is not owned by this user"
        if stat.S_IMODE(st.st_mode) & 0o077:
            return {}, f"{path.name} is readable by other users (chmod 600 it)"
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = None
            text = fh.read()
    except Exception as exc:  # noqa: BLE001 - never raise; never echo the content
        return {}, f"{path.name} unreadable ({type(exc).__name__})"
    finally:
        if fd is not None:
            os.close(fd)
    out: dict[str, str] = {}
    for line in text.splitlines():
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
    this module except as request headers. One source only: the process environment
    when it sets either key (then both are required), else the user's file."""
    global _live_keys_cache
    if _live_keys_cache is None:
        env_id = os.environ.get(LIVE_KEY_ID, "").strip()
        env_secret = os.environ.get(LIVE_SECRET, "").strip()
        if env_id or env_secret:
            problem = None if (env_id and env_secret) else (
                "the process environment sets only one of the two live keys")
            _live_keys_cache = (env_id, env_secret, problem) if not problem else ("", "", problem)
        else:
            found, problem = _read_live_file(live_file_path())
            _live_keys_cache = (found.get(LIVE_KEY_ID, ""), found.get(LIVE_SECRET, ""), problem)
    return _live_keys_cache


def _read_fresh_keys() -> tuple[str, str, str | None]:
    """The live keys as the environment / the user's file hold them NOW, without touching
    the cache the order paths use."""
    global _live_keys_cache
    kept = _live_keys_cache
    _live_keys_cache = None
    try:
        return live_keys()
    finally:
        _live_keys_cache = kept


async def revalidate_live_keys() -> str | None:
    """The morning re-check of the keys. Edited keys are adopted ONLY after they pass the
    account check themselves; until then (and whenever a re-read or the check fails) the
    keys validated at startup stay in use for every order path - Kill, closes, stops - and
    the problem is returned (it blocks new entries only)."""
    global _live_keys_cache
    key_id, secret, problem = _read_fresh_keys()
    if problem or not (key_id and secret):
        return problem or "the live keys are no longer set"
    current = live_keys()
    if (key_id, secret) == current[:2]:
        return None                              # unchanged: the account check follows
    why, acct = await _account_problem({"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret})
    if why:
        return f"the edited live keys failed the account check ({why}); the previous keys stay in use"
    if _account_pin is None or _fingerprint(acct) != _account_pin:
        return ("the edited live keys reach a different Alpaca account than the one this "
                "process trades; the previous keys stay in use")
    _live_keys_cache = (key_id, secret, None)    # validated: adopt
    logger.warning("Live keys rotated after the morning account check passed")
    return None


def live_keys_set() -> bool:
    key_id, secret, _ = live_keys()
    return bool(key_id and secret)


# --- quantity caps ----------------------------------------------------------------------
CAP_KEYS = ("xsp_iron_fly", "qqq_credit_spread")
# The dashboard's saved caps (ADR-0025), mirrored from strategy_caps by
# services/strategy_caps.refresh(). None: not read yet, and live mode then trades nothing.
_db_caps: dict[str, int] | None = None
_caps_unread_warned = False
# The day each strategy's entry was sized (its cap applied), for "today's entry" / "next".
_sized: dict[str, date] = {}


def set_db_caps(caps: dict[str, int] | None) -> None:
    global _db_caps
    _db_caps = None if caps is None else {k: int(v) for k, v in caps.items()}


def db_caps() -> dict[str, int] | None:
    return None if _db_caps is None else dict(_db_caps)


def env_cap(key: str) -> int | None:
    from app.config import get_settings
    s = get_settings()
    configured = {"xsp_iron_fly": s.xsp_fly_max_flies,
                  "qqq_credit_spread": s.qqq_spread_max_spreads}.get(key)
    return None if configured is None else max(0, int(configured))


def strategy_cap(key: str, saved: dict[str, int] | None = None) -> int | None:
    """The most units a strategy may trade a day. ``saved``: read-only views pass the
    rows they just read instead of the mirror (the monitor must not write it).

    Live (ADR-0025): the dashboard's saved cap; else XSP_FLY_MAX_FLIES /
    QQQ_SPREAD_MAX_SPREADS when set (a starting value, never a ceiling); else 1. If the
    saved caps could not be read yet, 0: nothing is sized from an unknown cap.
    Paper: the environment value when set, else no cap (the table is ignored)."""
    global _caps_unread_warned
    if not is_live() or key not in CAP_KEYS:
        return env_cap(key)
    caps = _db_caps if saved is None else saved
    if caps is None:
        if not _caps_unread_warned:
            _caps_unread_warned = True
            logger.error("Live caps not read from the database yet: entries size to 0")
        return 0
    if key in caps:
        return max(0, int(caps[key]))
    configured = env_cap(key)
    return DEFAULT_LIVE_CAP if configured is None else configured


def note_entry_sized(key: str, day: date) -> None:
    """A runner applied the cap to today's entry: a later change applies to the next one."""
    _sized[key] = day


def entry_sized_on(key: str) -> date | None:
    return _sized.get(key)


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
        if stamp and stamp != m:
            return (f"the database is stamped {stamp!r} but {ENV} is {m!r}: a {m} process "
                    f"never opens a {stamp} database")
        if m == LIVE and _account_pin is not None and "app_meta" in tables:
            account = (await conn.execute(text(
                "SELECT value FROM app_meta WHERE key = 'account'"))).scalar()
            if account and account != _account_pin:
                return ("the live database belongs to a different Alpaca account than these "
                        "keys reach: refusing")
        if stamp:
            return None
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
        if is_live() and _account_pin is not None:
            account = (await conn.execute(text(
                "SELECT value FROM app_meta WHERE key = 'account'"))).scalar()
            if not account:
                await conn.execute(text(
                    "INSERT INTO app_meta (key, value) VALUES ('account', :a)"), {"a": _account_pin})


# --- the startup check ----------------------------------------------------------------------
_startup_passed = False


def record_startup_result(why: str | None) -> None:
    """main.py's startup records how its own check ended; ``order_arming.arm`` reads it.
    Nothing else calls this: the 09:15 re-check runs the same check and must neither arm a
    process nor take a running one's pass away."""
    global _startup_passed
    _startup_passed = why is None


def startup_check_passed() -> bool:
    return _startup_passed


async def startup_check(engine) -> str | None:
    """Before the trader starts (and each morning in live mode): None if it may trade,
    else the reason it must not (the caller makes the process an observer and alerts).
    Paper: only the database stamp (identical behaviour otherwise). Live: the mode, the
    keys, the base URL cross-check, GET /v2/account on the live host, options trading
    approval, and the stamp. The reason never contains a key; a ``Passing`` one may clear
    by itself."""
    try:
        return await _checks(engine)
    except Exception as exc:  # noqa: BLE001 - a crash in the check is a refusal, never "trade"
        logger.exception("Account mode check crashed")
        return Brief(f"the account mode check failed ({type(exc).__name__})")


# sqlite results that can clear by themselves: busy, locked, a disk error, a full disk.
# Anything else (no permission, corrupt, a wrong table, not a database) is refused.
_DB_PASSING = {5, 6, 10, 13}


async def _checks(engine) -> str | None:
    m = mode()
    if m == "invalid":
        return f"{ENV} must be 'paper' or 'live' (got an unknown value): refusing to trade"
    if m == LIVE:
        why = await _live_checks()
        if why:
            return why
    else:
        from app.broker import alpaca_client as ac
        if not is_expected_url(ac.base_url()):
            return ("APCA_API_BASE_URL names a host other than the paper host while "
                    f"{ENV} is paper: refusing to trade")
    try:
        return await db_stamp_problem(engine)
    except Exception as exc:  # noqa: BLE001 - an unreadable stamp must not be guessed
        why = f"the database mode stamp could not be read ({type(exc).__name__})"
        code = getattr(getattr(exc, "orig", None), "sqlite_errorcode", None)
        return Brief(why) if code is not None and code & 0xFF in _DB_PASSING else why


async def password_is_set() -> bool:
    """ADR-0023: live mode requires the app password. Until the login module exists,
    no password can be set, so live mode always refuses (fail closed). Only an explicit
    True counts (a coroutine is awaited; anything else, or an error, is "no")."""
    try:
        from app.auth import session as auth_session      # the login PR
    except ImportError:
        return False
    try:
        result = auth_session.password_is_set()
        if inspect.isawaitable(result):
            result = await result
        return result is True
    except Exception:  # noqa: BLE001
        return False


async def _live_checks() -> str | None:
    from app.config import get_settings
    from app.settings_file import is_live_service
    if not is_live_service():
        return ("live mode runs only from the live service launcher (scripts/run_live.sh), "
                "never from another checkout")
    if not await password_is_set():
        return "live mode requires a password (ADR-0023): set one with the password CLI"
    key_id, secret, problem = live_keys()
    if problem:
        return f"live keys: {problem}"
    if not (key_id and secret):
        return (f"live mode needs {LIVE_KEY_ID} and {LIVE_SECRET} (backend/{LIVE_FILE}, "
                f"created by the user, or the process environment)")
    if not all(32 < ord(c) < 127 for c in key_id + secret):
        return "live keys: they contain characters that can't be part of a key"
    s = get_settings()
    if "apca_api_base_url" in s.model_fields_set and not is_expected_url(
            s.apca_api_base_url.strip().rstrip("/").removesuffix("/v2")):
        return ("APCA_API_BASE_URL is set to a non-live host: remove the APCA_API_BASE_URL "
                "line from backend/.env (live mode derives https://api.alpaca.markets)")
    why, acct = await _account_problem(None)
    if why:
        return why
    global _account_pin
    pin = _fingerprint(acct)
    if _account_pin is not None and pin != _account_pin:
        return ("the live keys now reach a different Alpaca account than the one this "
                "process started with: refusing (restart deliberately to change accounts)")
    _account_pin = pin
    return None


async def _account_problem(auth: dict | None) -> tuple[str | None, dict]:
    """GET /v2/account on the live host (with ``auth`` headers, or the cached keys) and the
    account rules: (reason, account). The reason never contains a key."""
    from app.broker import alpaca_client as ac
    try:
        acct = await ac.request("GET", "/v2/account", auth=auth)
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "status", None)
        why = (f"GET /v2/account on the live host failed ({type(exc).__name__}"
               f"{f' {status}' if status else ''})")
        if isinstance(exc, ac.PaperLockError):
            return why, {}                       # our own address check: a setup problem
        if status and 400 <= status < 500 and status not in (408, 429) and exc.from_alpaca:
            return (f"{why}: wrong keys for the live account?" if status in (401, 403)
                    else f"{why}: Alpaca refused the request"), {}
        # The network, a busy Alpaca, or a reply that isn't Alpaca's (a login page isn't
        # JSON: ValueError). Anything else is a fault of ours.
        if isinstance(exc, (ac.AlpacaError, httpx.HTTPError, OSError, ValueError)):
            return Passing(why), {}
        logger.exception("The live account check crashed")
        return Brief(why), {}
    if not isinstance(acct, dict) or not acct.get("account_number"):
        return Passing("GET /v2/account on the live host returned something other than an "
                       "Alpaca account"), {}
    if str(acct.get("status") or "").upper() == "ACCOUNT_UPDATED":
        return Brief("Alpaca is updating the live account (status ACCOUNT_UPDATED)"), acct
    if str(acct.get("status") or "").upper() != "ACTIVE":
        return f"the live account is not active (status {acct.get('status')})", acct
    if str(acct.get("account_number") or "").upper().startswith("PA"):
        return "the keys reach a paper account (PA...), not the live one", acct
    try:
        level = int(acct.get("options_trading_level") or acct.get("options_approved_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level < 3:
        return (f"the live account's options trading level is {level}: multi-leg spreads "
                f"need level 3"), acct
    logger.warning("LIVE account check passed: options level %s, pattern_day_trader=%s, "
                   "equity %s", level, acct.get("pattern_day_trader"), acct.get("equity"))
    return None, acct


RECHECK_TRIES = (0, 60, 180)        # s before each try: a network blip isn't a refusal
_entries_block: tuple[str, object] | None = None      # (reason, the ET day it applies to)


def _today_et():
    from datetime import datetime
    from app.services import market
    return datetime.now(market.ET).date()


LEFTOVER_REASON = ("the settings still have an ENABLE_LIVE_ORDERS line that isn't \"true\", from "
                   "the removed order-routing switch: new entries are blocked. Delete the "
                   "whole line, then restart through SYSTEM MAINTAINENCE")


def leftover_switch_off() -> bool:
    """ADR-0029, for one release: a "false" (or anything not clearly true) left behind by the
    removed switch. Whoever wrote it wanted no orders, so the armed service opens nothing new. Nothing clears it but the
    line's removal and a restart: not the 09:15 pass, not a new day."""
    from app.config import get_settings
    from app.engine import order_arming
    return order_arming.is_armed() and not get_settings().enable_live_orders


async def alert_leftover_switch() -> None:
    """Once at startup. Never raises."""
    if not leftover_switch_off():
        return
    import asyncio
    logger.error("NEW ENTRIES BLOCKED: %s", LEFTOVER_REASON)
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"New entries are blocked: {LEFTOVER_REASON}. Kill, closes "
            f"and stops still work.", {"mode": mode()}), timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop startup
        logger.exception("Leftover switch alert failed")


def settings_problems() -> list[dict]:
    """Every settings line the app can't use (app.settings_check), for the dashboard, the alert
    and the entry blocks. Names and line numbers, never a value. Always the same keys:
    ``setting`` (or None), ``line`` (only for a line tied to no setting), ``used`` (what the app
    does instead, or None), ``text`` (a sentence, only when numbers don't fit together) and
    ``blocks`` (whose new entries: "QQQ", "XSP", both, or none)."""
    from app import settings_check as sc
    from app.config import get_settings
    s = get_settings()
    saved = db_caps()

    def item(blocks, **kw):
        return {"setting": None, "line": None, "used": None, "text": None, **kw,
                "blocks": [_LABEL[k] for k in _LABEL if k in blocks]}
    out = []
    for n in s.bad_settings():
        blocks = sc.owners(n)
        if n in sc.CAPS and is_live() and saved is not None and sc.CAPS[n] in saved:
            blocks = ()                     # the cap saved on the dashboard replaces the line
        out.append(item(blocks, setting=n.upper(), used=sc.used(n, type(s).model_fields[n].annotation)))
    out += [item(tuple(_LABEL), line=n) for n in s.bad_lines()]
    for k in _LABEL:
        if (names := _unfit(k)):
            what = " and ".join(n.upper() for n in names) if len(names) == 2 \
                else f"the {_LABEL[k]} numbers"
            out.append(item((k,), used="defaults used", text=f"{what} don't fit together"))
    return out


def _problem_text(p: dict) -> str:
    if p["line"] is not None:
        return f"line {p['line']} (can't be read)"
    return f"{p['setting'] or p['text']} ({p['used']})"


def _settings_block(key: str) -> str | None:
    """The bad settings that keep this strategy from opening anything."""
    label = _LABEL[key]
    if not (bad := [_problem_text(p) for p in settings_problems() if label in p["blocks"]]):
        return None
    return (f"bad settings: {'; '.join(bad)}. No new {label} entries until that is fixed "
            f"and the service restarted through SYSTEM MAINTAINENCE")


def entries_blocked_by_settings() -> list[str]:
    """Whose entries are blocked by bad settings alone; [] while another reason blocks both."""
    if entries_block_reason() is not None:
        return []
    return [label for k, label in _LABEL.items() if _settings_block(k)]


_LABEL = {"qqq_credit_spread": "QQQ", "xsp_iron_fly": "XSP"}


def _unfit(key: str) -> tuple[str, ...]:
    if key == "xsp_iron_fly":
        from app.strategies.iron_fly.params import IronFlyParams
        return IronFlyParams.unfit_settings()
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    return QqqSpreadParams.unfit_settings()


def entries_blocked_text() -> str | None:
    """For the dashboard: the block on both strategies, or each one's own."""
    if (both := entries_block_reason()) is not None:
        return both
    return " / ".join(w for k in _LABEL if (w := _settings_block(k))) or None


def bad_settings_text() -> list[str]:
    """``settings_problems`` in words."""
    return [_problem_text(p) for p in settings_problems()]


async def alert_bad_settings() -> None:
    """Once at startup, one alert for all of them. Never raises."""
    import asyncio
    try:
        if not (bad := bad_settings_text()):
            return
        blocked = [_LABEL[k] for k in _LABEL if _settings_block(k)]
        what = (f"No new {' or '.join(blocked)} entries until they are fixed and the service "
                f"restarted through SYSTEM MAINTAINENCE. Kill, closes and stops still work."
                if blocked else "They block no trading.")
        logger.error("BAD SETTINGS: %s", "; ".join(bad))
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"Settings that can't be used: {'; '.join(bad)}. {what}",
            {"mode": mode()}), timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop startup
        logger.exception("Bad settings alert failed")


def entries_block_reason(key: str | None = None) -> str | None:
    """Why NEW entries are stopped, else None: the leftover of the removed switch, today's
    failed morning re-check (live), or, for the strategy ``key``, its own bad settings. The re-check's block
    lasts the day it was set (a holiday or a missed pass never carries it over). Never blocks Kill, flatten, stops or protective
    closes: those keep working."""
    if leftover_switch_off():
        return LEFTOVER_REASON
    if _entries_block is not None and _entries_block[1] == _today_et():
        return _entries_block[0]
    return _settings_block(key) if key in _LABEL else None


def _set_entries_block(reason: str | None) -> None:
    global _entries_block
    _entries_block = None if reason is None else (reason, _today_et())


async def morning_recheck(engine=None, sleep=None) -> str | None:
    """One morning: the check, retried with backoff; a lasting failure blocks new entries
    (and alerts once); a pass clears the block. A crash counts as a failure."""
    import asyncio
    sleep = sleep or asyncio.sleep
    if engine is None:
        from app.db.base import engine
    why = None
    for wait in RECHECK_TRIES:
        if wait:
            await sleep(wait)
        why = await revalidate_live_keys()       # adopts edited keys only once validated
        if why is None:
            why = await startup_check(engine)
        if why is None:
            _set_entries_block(None)
            return None
    _set_entries_block(f"the morning live account check failed: {why}")
    logger.error("NEW ENTRIES BLOCKED (live): %s", why)
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"New live entries are blocked for today: the morning "
            f"account check failed ({why}). Kill and closes still work.", {"mode": mode()}),
            timeout=10)
    except Exception:  # noqa: BLE001
        logger.exception("Account mode alert failed")
    return why


async def daily_recheck(now_fn=None, sleep=None) -> None:
    """Live mode only: re-run the check each trading morning at 09:15 ET, before the
    day's first entry. Never raises."""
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
            await morning_recheck(sleep=sleep)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a crash blocks entries, never "keep going"
            logger.exception("Live account morning re-check crashed")
            reason = f"the morning live account check crashed ({type(exc).__name__})"
            _set_entries_block(reason)
            try:
                from app.services.alerts import send_alert
                await asyncio.wait_for(send_alert(
                    "account_mode_check", f"New live entries are blocked for today: {reason}. "
                    f"Kill and closes still work.", {"mode": mode()}), timeout=10)
            except Exception:  # noqa: BLE001
                logger.exception("Account mode alert failed")


async def unfinished_text() -> str:
    """" Not managed meanwhile: ..." naming every trading day still in flight, for the alert
    of a live service that can't trade. Only the live service says it (a backend started by
    hand can't know who manages them). Never raises: the alert goes out either way."""
    import asyncio

    from app import settings_file
    if not settings_file.is_live_service():
        return ""
    try:
        days = await asyncio.wait_for(_unfinished_days(), timeout=5)
    except Exception:  # noqa: BLE001 - e.g. a database this version hasn't migrated yet
        logger.exception("Unfinished trading days could not be read")
        return " The list of unfinished trading days could not be read: check Alpaca."
    return f" Not managed meanwhile: {', '.join(days)}." if days else ""


async def _unfinished_days() -> list[str]:
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models import IronFlySession, QqqSpreadSession, TradeRecord
    from app.services.strategy_summary import et_date
    live = ("entering", "open", "closing", "expiry_pending", "shares_open")
    out = []
    async with session_scope() as db:
        # An "error" day is unfinished while a leg of it is still open: its expiry is booked.
        legs = {(t.strategy_key, et_date(t.entry_time)) for t in (await db.execute(
            select(TradeRecord).where(TradeRecord.status == "open",
                                      TradeRecord.transmitted.is_(True)))).scalars()}
        for model in (QqqSpreadSession, IronFlySession):
            rows = (await db.execute(select(model.strategy_key, model.session_date, model.status)
                                     .where(model.status.in_((*live, "error")))
                                     .order_by(model.session_date))).all()
            out += [f"{key} {day} ({status})" for key, day, status in rows
                    if status != "error" or (key, day) in legs]
    return out


async def refuse_trading(reason: str) -> None:
    """Make this process an observer (every write refused) and alert once."""
    from app.engine import trader_lock
    trader_lock.force_observer(f"account mode check failed ({mode()} mode): {reason}")
    logger.error("TRADER REFUSED (%s mode): %s", mode(), reason)
    try:
        import asyncio
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(
            "account_mode_check", f"The trader did not start ({mode()} mode): {reason}. "
            f"Nothing trades and Kill doesn't work until the service is restarted, which is "
            f"needed once the cause is gone. Close anything still open in Alpaca's own app."
            f"{await unfinished_text()}",
            {"mode": mode()}), timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop this
        logger.exception("Account mode alert failed")
