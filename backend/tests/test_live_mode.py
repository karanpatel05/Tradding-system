"""Live mode (ALPACA_ACCOUNT_MODE=live, real money; the user's 12-21 decision, ARCHITECT's
spec section 8): the mode from the process environment only, the host derived from it,
the live keys never leaving the request headers, the startup check refusing on any
mismatch, the database mode stamp, the per-strategy caps, and the mode on /health.
With the mode unset everything is paper, exactly as before."""
import json
import logging
import os
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.broker import account_mode as am
from app.broker import alpaca_client as ac
from app.config import get_settings

KEY_ID, SECRET = "LIVEKEYSENTINEL0001", "LIVESECRETSENTINEL0002"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (am.ENV, am.LIVE_KEY_ID, am.LIVE_SECRET):
        monkeypatch.delenv(k, raising=False)
    am.reset()
    yield
    am.reset()


def live(monkeypatch, keys=True, tmp_path=None, password=True, launcher=True):
    """Live mode, independent of any backend/.env: APCA_API_BASE_URL counts as unset; the
    live launcher's flag and a set password (stand-in until the login PR) by default."""
    s = get_settings()
    monkeypatch.setattr(s, "__pydantic_fields_set__",
                        set(s.model_fields_set) - {"apca_api_base_url"})
    async def _password():
        return password
    monkeypatch.setattr(am, "password_is_set", _password)
    if launcher:
        monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    else:
        monkeypatch.delenv("TS_LIVE_SERVICE", raising=False)
    monkeypatch.setenv(am.ENV, "live")
    if keys:
        monkeypatch.setenv(am.LIVE_KEY_ID, KEY_ID)
        monkeypatch.setenv(am.LIVE_SECRET, SECRET)
    if tmp_path is not None:      # never the real backend/.env.live
        monkeypatch.setattr(am, "live_file_path", lambda: tmp_path / ".env.live")
    else:
        monkeypatch.setattr(am, "live_file_path", lambda: os.devnull + ".absent")
    am.reset()


# --- the mode and the host ---------------------------------------------------------------
@pytest.mark.parametrize("raw, mode", [(None, "paper"), ("", "paper"), ("paper", "paper"),
                                       ("PAPER", "paper"), (" live ", "live"), ("LIVE", "live"),
                                       ("prod", "invalid"), ("real", "invalid")])
def test_mode_parsing(monkeypatch, raw, mode):
    if raw is not None:
        monkeypatch.setenv(am.ENV, raw)
    assert am.mode() == mode


def test_the_mode_never_comes_from_the_settings_file(monkeypatch):
    # backend/.env can't set it: only os.environ is read (pydantic ignores the extra key).
    monkeypatch.setattr(get_settings(), "environment", "live", raising=False)
    assert am.mode() == "paper"


@pytest.mark.usefixtures("armed")
def test_unset_is_paper_exactly_as_before(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    assert ac.base_url() == "https://paper-api.alpaca.markets"
    assert ac.trading_base() == "https://paper-api.alpaca.markets"
    monkeypatch.setattr(s, "apca_api_base_url", "https://api.alpaca.markets")
    with pytest.raises(ac.PaperLockError, match="paper-api.alpaca.markets"):
        ac.trading_base()
    assert am.strategy_cap("xsp_iron_fly") is None and am.strategy_cap("qqq_credit_spread") is None


@pytest.mark.usefixtures("armed")
def test_live_derives_the_live_host_for_reads_and_writes(monkeypatch):
    live(monkeypatch)
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://paper-api.alpaca.markets")
    assert ac.base_url() == "https://api.alpaca.markets"
    assert ac.trading_base() == "https://api.alpaca.markets"
    assert ac.is_expected_url("https://api.alpaca.markets")
    for other in ("https://paper-api.alpaca.markets", "http://api.alpaca.markets",
                  "https://api.alpaca.markets:8443", "https://u:p@api.alpaca.markets",
                  "https://api.alpaca.markets.evil.com"):
        assert not ac.is_expected_url(other), other


def test_an_invalid_mode_refuses_every_write(monkeypatch):
    monkeypatch.setenv(am.ENV, "prod")
    assert am.expected_host() is None and not ac.configured()
    with pytest.raises(ac.PaperLockError):
        ac.trading_base()


@pytest.mark.usefixtures("armed")
def test_the_trade_stream_url_follows_the_mode(monkeypatch):
    from app.broker import trade_stream
    live(monkeypatch)
    assert trade_stream.stream_url().startswith("wss://api.alpaca.markets/")


# --- the live keys ---------------------------------------------------------------------------
def test_live_uses_only_the_live_keys(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PAPERKEY")
    monkeypatch.setattr(s, "apca_api_secret_key", "PAPERSECRET")
    live(monkeypatch, keys=False)
    assert not ac.configured()                         # never a fallback to the paper keys
    monkeypatch.setenv(am.LIVE_KEY_ID, KEY_ID)
    monkeypatch.setenv(am.LIVE_SECRET, SECRET)
    am.reset()
    assert ac.configured()
    assert ac.headers() == {"APCA-API-KEY-ID": KEY_ID, "APCA-API-SECRET-KEY": SECRET}


def test_live_keys_from_the_users_file(monkeypatch, tmp_path):
    f = tmp_path / ".env.live"
    f.write_text(f"# the user's file\n{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}='{SECRET}'\n")
    f.chmod(0o600)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert am.live_keys() == (KEY_ID, SECRET, None)
    f.chmod(0o644)                                      # readable by others: refused
    am.reset()
    key_id, secret, problem = am.live_keys()
    assert (key_id, secret) == ("", "") and "chmod 600" in problem


@pytest.mark.parametrize("key", ["APCA_LIVE_API_KEY_ID", "APCA_LIVE_API_SECRET_KEY",
                                 "ALPACA_ACCOUNT_MODE", "alpaca_account_mode", "APCA_LIVE_OTHER"])
def test_the_settings_file_refuses_the_mode_and_live_keys(key):
    from app import settings_file
    with pytest.raises(ValueError):           # refused (lower case: not even a valid key)
        settings_file._check({key: "x"})


@pytest.mark.asyncio
async def test_live_keys_never_leak(monkeypatch, caplog, tmp_path):
    """Sentinel keys appear in no response, no /health, no reason and no log line."""
    import httpx
    from app.main import health
    from app.services import alpaca_status as svc
    live(monkeypatch)
    seen_headers = []

    def handler(req):
        seen_headers.append(dict(req.headers))
        return httpx.Response(401, json={"message": "forbidden"})
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(svc.httpx, "AsyncClient", factory)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)
    caplog.set_level(logging.DEBUG)
    blobs = [json.dumps(await health()), json.dumps(await svc.fetch_alpaca_status(force=True))]
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/live.db")
    blobs.append(str(await am.startup_check(engine)))
    await engine.dispose()
    blobs.append(caplog.text)
    assert seen_headers and seen_headers[0].get("apca-api-key-id") == KEY_ID   # used, not shown
    for blob in blobs:
        assert KEY_ID not in blob and SECRET not in blob


# --- the startup check -----------------------------------------------------------------------
async def _engine(tmp_path, name="db"):
    return create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}.sqlite")


def _account(monkeypatch, acct=None, exc=None):
    async def request(method, path, **kw):
        assert (method, path) == ("GET", "/v2/account")
        if exc:
            raise exc
        return acct
    monkeypatch.setattr(ac, "request", request)


GOOD = {"status": "ACTIVE", "options_trading_level": 3, "pattern_day_trader": False,
        "equity": "12000", "account_number": "512345678"}


@pytest.mark.asyncio
async def test_a_good_live_start_passes_and_stamps_a_fresh_db(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert await am.startup_check(engine) is None
    await am.stamp_db(engine)
    from sqlalchemy import text
    async with engine.connect() as c:
        assert (await c.execute(text("SELECT value FROM app_meta WHERE key='mode'"))).scalar() == "live"
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_refuses_an_unknown_mode(monkeypatch, tmp_path):
    monkeypatch.setenv(am.ENV, "prod")
    engine = await _engine(tmp_path)
    assert "must be 'paper' or 'live'" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_refuses_missing_live_keys(monkeypatch, tmp_path):
    live(monkeypatch, keys=False)
    engine = await _engine(tmp_path)
    assert "needs APCA_LIVE_API_KEY_ID" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_refuses_a_paper_base_url_set_in_the_settings(monkeypatch, tmp_path):
    live(monkeypatch)
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    s.model_fields_set.add("apca_api_base_url")
    try:
        engine = await _engine(tmp_path)
        assert "remove the APCA_API_BASE_URL line" in await am.startup_check(engine)
        await engine.dispose()
    finally:
        s.model_fields_set.discard("apca_api_base_url")


@pytest.mark.asyncio
async def test_check_accepts_the_live_url_set_explicitly(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_base_url", "https://api.alpaca.markets/v2")
    s.model_fields_set.add("apca_api_base_url")
    try:
        engine = await _engine(tmp_path)
        assert await am.startup_check(engine) is None
        await engine.dispose()
    finally:
        s.model_fields_set.discard("apca_api_base_url")


@pytest.mark.asyncio
async def test_check_refuses_when_the_live_account_read_fails(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, exc=ac.AlpacaError(401, "unauthorized"))
    engine = await _engine(tmp_path)
    assert "GET /v2/account on the live host failed (AlpacaError 401)" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("acct, words", [
    ({**GOOD, "options_trading_level": 2}, "options trading level is 2"),
    ({**GOOD, "options_trading_level": None}, "options trading level is 0"),
    ({**GOOD, "status": "ACCOUNT_CLOSED"}, "not active"),
])
async def test_check_refuses_an_account_not_ready(monkeypatch, tmp_path, acct, words):
    live(monkeypatch)
    _account(monkeypatch, acct)
    engine = await _engine(tmp_path)
    assert words in await am.startup_check(engine)
    await engine.dispose()


async def _stamped(engine, mode):
    from sqlalchemy import text
    async with engine.begin() as c:
        await c.execute(text("CREATE TABLE app_meta (key VARCHAR(32) PRIMARY KEY, value VARCHAR(32))"))
        await c.execute(text("INSERT INTO app_meta VALUES ('mode', :m)"), {"m": mode})


@pytest.mark.asyncio
async def test_a_live_process_refuses_a_paper_stamped_db(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    await _stamped(engine, "paper")
    assert "stamped 'paper'" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_paper_process_refuses_a_live_stamped_db(tmp_path):
    engine = await _engine(tmp_path)
    await _stamped(engine, "live")
    assert "stamped 'live'" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_live_process_refuses_the_unstamped_paper_db_with_history(monkeypatch, tmp_path):
    """run_live.sh failing to switch DATABASE_URL: today's trading.db has no stamp but has
    trades - the live process must not claim it."""
    from sqlalchemy import text
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    async with engine.begin() as c:
        await c.execute(text("CREATE TABLE trades (id INTEGER PRIMARY KEY)"))
        await c.execute(text("INSERT INTO trades (id) VALUES (1)"))
    assert "not a fresh live database" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_paper_accepts_todays_unstamped_db_and_stamps_it_paper(tmp_path):
    from sqlalchemy import text
    engine = await _engine(tmp_path)
    async with engine.begin() as c:
        await c.execute(text("CREATE TABLE trades (id INTEGER PRIMARY KEY)"))
        await c.execute(text("INSERT INTO trades (id) VALUES (1)"))
    assert await am.startup_check(engine) is None
    await am.stamp_db(engine)
    await am.stamp_db(engine)                                      # once
    async with engine.connect() as c:
        assert (await c.execute(text("SELECT count(*), max(value) FROM app_meta"))).one() == (1, "paper")
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_refused_check_makes_the_process_an_observer_and_alerts(monkeypatch):
    from app.engine import trader_lock
    alerts = []

    async def send_alert(kind, msg, data=None):
        alerts.append((kind, msg))
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    try:
        await am.refuse_trading("the database is stamped 'paper'")
        assert trader_lock.is_observer() and not trader_lock.health()["trader"]
        assert "the database is stamped 'paper'" in trader_lock.health()["trader_reason"]
        with pytest.raises(ac.TraderLockError):
            ac.trading_base()
        assert alerts and alerts[0][0] == "account_mode_check"
    finally:
        trader_lock.release()


@pytest.mark.asyncio
async def test_the_daily_recheck_runs_the_morning_check_at_0915(monkeypatch):
    from datetime import datetime
    from app.services import market
    live(monkeypatch)
    ran = []

    async def morning(engine=None, sleep=None):
        ran.append(1)
        raise SystemExit                         # stop the loop after one morning
    monkeypatch.setattr(am, "morning_recheck", morning)
    now = datetime(2026, 12, 22, 9, 0, tzinfo=market.ET)        # a Tuesday
    times = iter([now, now, now.replace(hour=9, minute=15)])
    slept = []

    async def sleep(s):
        slept.append(s)
    with pytest.raises(SystemExit):
        await am.daily_recheck(now_fn=lambda: next(times), sleep=sleep)
    assert slept == [900.0] and ran == [1]


@pytest.mark.asyncio
async def test_the_daily_recheck_does_nothing_in_paper():
    await am.daily_recheck(sleep=None)          # returns at once


# --- the caps ----------------------------------------------------------------------------------
def test_caps_default_to_one_in_live_and_follow_the_settings(monkeypatch):
    live(monkeypatch)
    assert am.strategy_cap("xsp_iron_fly") == 1 and am.strategy_cap("qqq_credit_spread") == 1
    assert am.capped("qqq_credit_spread", 40) == 1 and am.capped("other", 40) == 40
    s = get_settings()
    monkeypatch.setattr(s, "qqq_spread_max_spreads", 3)
    monkeypatch.setattr(s, "xsp_fly_max_flies", 0)
    assert am.capped("qqq_credit_spread", 40) == 3 and am.capped("xsp_iron_fly", 2) == 0
    assert am.capped("qqq_credit_spread", 2) == 2                 # a maximum, not a minimum


@pytest.mark.asyncio
async def test_the_fund_snapshot_position_is_capped(monkeypatch):
    from datetime import date
    from app.services import fund_allocation as fa
    live(monkeypatch)

    async def snap(day):
        return {"equity": 100000.0, "allocations": {"qqq_credit_spread": {
            "percent": 50.0, "fund": 50000.0, "position": 50, "unit": "spread", "per_unit": 1000.0}}}
    monkeypatch.setattr(fa, "snapshot_for", snap)
    assert (await fa.fund_sizing("qqq_credit_spread", date(2026, 12, 22))).position == 1


async def _fresh_qqq_day():
    """The QQQ harness's day, emptied (as test_qqq_fund_sizing's fixture does)."""
    from sqlalchemy import delete
    from app.db.base import init_db, session_scope
    from app.db.models import FundSnapshot, QqqSpreadSession, TradeRecord
    from tests.test_qqq_fund_sizing import KEY
    await init_db()
    async with session_scope() as db:
        await db.execute(delete(FundSnapshot))
        await db.execute(delete(QqqSpreadSession).where(QqqSpreadSession.strategy_key == KEY))
        await db.execute(delete(TradeRecord).where(TradeRecord.strategy_key == KEY))


@pytest.mark.asyncio
async def test_qqq_live_entry_sends_at_most_the_cap(monkeypatch):
    from tests.test_qqq_fund_sizing import PLAN, _runner, fs, run_until
    await _fresh_qqq_day()
    live(monkeypatch)

    async def fund_fn(d):
        return fs(40, 40000.0)                  # the snapshot says 40; the cap says 1
    r, clock, broker = _runner(fund_fn, max_contracts=5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits and {s["qty"] for s in broker.submits} == {1}


@pytest.mark.asyncio
async def test_qqq_live_never_sizes_from_max_contracts(monkeypatch):
    """ADR-0025: live sizes only from the fund snapshot. The fixed-size branch (no fund_fn,
    max_contracts) is refused, so a large dashboard cap can never size from it."""
    from app.strategies.qqq_credit_spread import store
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, run_until
    await _fresh_qqq_day()
    live(monkeypatch)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", 50)
    r, clock, broker = _runner(None, max_contracts=5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert broker.submits == []
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "fund snapshot" in sess["reason"]


@pytest.mark.asyncio
async def test_xsp_live_entry_trades_at_most_the_cap_on_every_leg(monkeypatch):
    """Equity 10,000 sizes 2 flies; live caps it at 1 (including the partial-fill path)."""
    from dataclasses import replace
    from tests.test_iron_fly_sim import (D, P, FakeFeed, SimClock, TestExec, _clean, at,
                                         flat, make)
    await _clean()
    live(monkeypatch)
    try:
        clock = SimClock(at(D, 9, 0))
        feed = FakeFeed(clock, flat(600.0))
        runner = make(clock, feed, replace(P, entry_price_basis="mid"), equity=10_000,
                      executor=TestExec(feed, clock, max_fill_qty=1))
        s = await runner.run_session(D)
        assert s["contracts"] == 1 and all(l["qty"] == 1 for l in s["legs"])
    finally:
        await _clean()                  # leave no XSP session for later tests


# --- the dashboard -----------------------------------------------------------------------------
def test_the_status_route_reports_the_mode_and_health_is_unchanged(monkeypatch):
    import asyncio
    from app.main import health
    from app.routers.system import account_status
    out = account_status()
    assert (out["mode"], out["broker"]) == ("paper", "alpaca-paper") and "live_keys_set" not in out
    assert out["live_orders_enabled"] == get_settings().enable_live_orders
    assert "mode" not in asyncio.run(health())          # ADR-0023: off the public probe
    live(monkeypatch)
    out = account_status()
    assert (out["mode"], out["broker"], out["live_keys_set"]) == ("live", "alpaca-live", True)
    assert KEY_ID not in json.dumps(out) and SECRET not in json.dumps(out)


@pytest.mark.asyncio
async def test_the_sizing_preview_shows_the_cap(monkeypatch):
    from datetime import date
    from app.services import fund_allocation as fa

    async def snap(day):
        return {"equity": 100000.0, "allocations": {"qqq_credit_spread": {
            "percent": 50.0, "fund": 50000.0, "position": 50, "unit": "spread", "per_unit": 1000.0}}}
    monkeypatch.setattr(fa, "today_snapshot", snap)
    pv = await fa.preview_sizing("qqq_credit_spread", date(2026, 12, 22))
    assert (pv["units"], pv["max_units"]) == (50, None)
    live(monkeypatch)
    pv = await fa.preview_sizing("qqq_credit_spread", date(2026, 12, 22))
    assert (pv["units"], pv["max_units"]) == (1, 1)


# --- mixed states (SYSTEM MAINTAINENCE's rollback checklist) ---------------------------------
def test_paper_with_only_live_keys_uses_no_live_key(monkeypatch):
    """mode=paper: the live keys are never read; paper keys only (none set -> no orders)."""
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "")
    monkeypatch.setattr(s, "apca_api_secret_key", "")
    monkeypatch.setenv(am.LIVE_KEY_ID, KEY_ID)
    monkeypatch.setenv(am.LIVE_SECRET, SECRET)
    assert am.mode() == "paper" and not ac.configured()
    assert KEY_ID not in json.dumps(ac.headers()) and SECRET not in json.dumps(ac.headers())


def test_paper_with_both_key_sets_uses_the_paper_keys(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PAPERKEY")
    monkeypatch.setattr(s, "apca_api_secret_key", "PAPERSECRET")
    monkeypatch.setenv(am.LIVE_KEY_ID, KEY_ID)
    monkeypatch.setenv(am.LIVE_SECRET, SECRET)
    assert ac.headers() == {"APCA-API-KEY-ID": "PAPERKEY", "APCA-API-SECRET-KEY": "PAPERSECRET"}


def test_live_with_both_key_sets_uses_the_live_keys(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PAPERKEY")
    monkeypatch.setattr(s, "apca_api_secret_key", "PAPERSECRET")
    live(monkeypatch)
    assert ac.headers() == {"APCA-API-KEY-ID": KEY_ID, "APCA-API-SECRET-KEY": SECRET}


@pytest.mark.usefixtures("armed")
def test_paper_with_no_base_url_uses_the_default_paper_host(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "__pydantic_fields_set__", set(s.model_fields_set) - {"apca_api_base_url"})
    monkeypatch.setattr(s, "apca_api_base_url", type(s).model_fields["apca_api_base_url"].default)
    assert ac.trading_base() == "https://paper-api.alpaca.markets"


@pytest.mark.asyncio
async def test_live_alerts_and_journal_lines_say_live(monkeypatch):
    from app.services import alerts as alerts_mod
    got = []

    async def channel(kind, msg, data):
        got.append(msg)
    monkeypatch.setattr(alerts_mod, "_CHANNELS", [channel])
    await alerts_mod.send_alert("k", "paper text")
    live(monkeypatch)
    await alerts_mod.send_alert("k", "real money")
    await alerts_mod.send_alert("k", "[LIVE] already")
    assert got == ["paper text", "[LIVE] real money", "[LIVE] already"]



# --- CODE REVIEWER round 1 on 08af021 -----------------------------------------------------
@pytest.mark.asyncio
async def test_live_without_a_password_refuses(monkeypatch, tmp_path):
    """Blocker (ADR-0023): until the login PR, live mode can never start trading."""
    live(monkeypatch, password=False)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert "live mode requires a password (ADR-0023)" in await am.startup_check(engine)
    await engine.dispose()
    monkeypatch.undo()
    # undo() also dropped conftest's temp secrets folder: never read the real one
    monkeypatch.setenv("TS_SECRETS_DIR", str(tmp_path / "no-secrets"))
    am.reset()
    assert await am.password_is_set() is False      # no password file: still refused


@pytest.mark.asyncio
async def test_live_outside_the_live_launcher_refuses(monkeypatch, tmp_path):
    live(monkeypatch, launcher=False)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert "only from the live service launcher" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("acct, words", [
    ({**GOOD, "status": None}, "not active"),
    ({**GOOD, "account_number": "PA3ABCDEF"}, "paper account"),
])
async def test_check_refuses_a_missing_status_or_a_paper_account(monkeypatch, tmp_path, acct, words):
    live(monkeypatch)
    _account(monkeypatch, acct)
    engine = await _engine(tmp_path)
    assert words in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_paper_with_a_live_base_url_refuses(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    engine = await _engine(tmp_path)
    assert "other than the paper host" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_crash_in_the_check_or_the_stamp_is_a_refusal(monkeypatch, tmp_path):
    async def boom(engine):
        raise RuntimeError("db gone")
    monkeypatch.setattr(am, "db_stamp_problem", boom)
    engine = await _engine(tmp_path)
    assert "stamp could not be read" in await am.startup_check(engine)

    async def crash(engine):
        raise RuntimeError("bug")
    monkeypatch.setattr(am, "_checks", crash)
    assert "check failed (RuntimeError)" in await am.startup_check(engine)
    await engine.dispose()


def test_a_group_readable_key_file_is_refused(monkeypatch, tmp_path):
    f = tmp_path / ".env.live"
    f.write_text(f"{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}={SECRET}\n")
    f.chmod(0o640)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    key_id, secret, problem = am.live_keys()
    assert (key_id, secret) == ("", "") and "chmod 600" in problem
    assert KEY_ID not in problem and SECRET not in problem


def test_a_symlinked_key_file_is_refused(monkeypatch, tmp_path):
    real = tmp_path / "real"
    real.write_text(f"{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}={SECRET}\n")
    real.chmod(0o600)
    (tmp_path / ".env.live").symlink_to(real)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    key_id, secret, problem = am.live_keys()
    assert (key_id, secret) == ("", "") and "symlink is refused" in problem


def test_bad_key_file_content_never_raises(monkeypatch, tmp_path):
    f = tmp_path / ".env.live"
    f.write_bytes(b"\xff\xfe not utf-8")
    f.chmod(0o600)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert "unreadable" in am.live_keys()[2]


def test_the_env_supplies_both_live_keys_or_none(monkeypatch, tmp_path):
    f = tmp_path / ".env.live"
    f.write_text(f"{am.LIVE_SECRET}={SECRET}\n")
    f.chmod(0o600)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    monkeypatch.setenv(am.LIVE_KEY_ID, KEY_ID)          # id from env, secret only in the file
    am.reset()
    key_id, secret, problem = am.live_keys()
    assert (key_id, secret) == ("", "") and "only one of the two live keys" in problem


def test_live_headers_never_carry_the_paper_keys(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PAPERKEY")
    monkeypatch.setattr(s, "apca_api_secret_key", "PAPERSECRET")
    live(monkeypatch, keys=False)
    assert "PAPER" not in json.dumps(ac.headers())


def test_the_mode_is_never_read_from_the_settings_file(monkeypatch, tmp_path):
    """A real settings-file probe: ALPACA_ACCOUNT_MODE=live in the .env stays paper."""
    from app import settings_file
    env = tmp_path / ".env"
    env.write_text("ALPACA_ACCOUNT_MODE=live\nAPCA_LIVE_API_KEY_ID=x\n")
    monkeypatch.setattr(settings_file, "env_path", lambda: env)
    get_settings.cache_clear()
    try:
        get_settings()
        assert am.mode() == "paper" and "ALPACA_ACCOUNT_MODE" not in os.environ
    finally:
        get_settings.cache_clear()


def test_force_observer_releases_the_lock_and_has_its_own_reason(tmp_path, monkeypatch):
    import asyncio
    import fcntl
    from app.engine import trader_lock
    monkeypatch.delenv(trader_lock.OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(trader_lock, "ACQUIRE_WAIT_SECONDS", 0.0)
    url = f"sqlite+aiosqlite:///{tmp_path}/lock.db"
    asyncio.run(trader_lock.acquire(url))
    path = trader_lock.lock_path_for(url)
    try:
        trader_lock.force_observer("account mode check failed (live mode): x")
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)          # free: released
        finally:
            os.close(fd)
        assert trader_lock.forced()
        assert trader_lock.detail().startswith("blocked: account mode check failed")
        assert "another backend" not in trader_lock.detail()
    finally:
        trader_lock.release()


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_a_failed_morning_check_blocks_new_entries_only(monkeypatch):
    """Retried with backoff; a lasting failure sets the entries block (one alert); Kill and
    closes still work (no observer, keys kept); a later pass clears it."""
    from app.engine import trader_lock
    live(monkeypatch)
    results = iter(["blip", "blip", "the live account read failed", None])
    alerts, slept = [], []

    async def check(engine):
        return next(results)

    async def send_alert(kind, msg, data=None):
        alerts.append(msg)

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(am, "startup_check", check)
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    try:
        assert await am.morning_recheck(engine=object(), sleep=sleep) == "the live account read failed"
        assert slept == [60, 180] and len(alerts) == 1 and "Kill and closes still work" in alerts[0]
        assert am.entries_block_reason().startswith("the morning live account check failed")
        assert not trader_lock.is_observer() and ac.trading_base() and ac.configured()
        assert await am.morning_recheck(engine=object(), sleep=sleep) is None
        assert am.entries_block_reason() is None
    finally:
        am._set_entries_block(None)


@pytest.mark.asyncio
async def test_a_blocked_morning_skips_todays_qqq_entry_and_the_worker_keeps_running(monkeypatch):
    """Blocker 1 (round 2): the block is today's entry decision, never the pause path."""
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store
    await _fresh_qqq_day()
    live(monkeypatch)

    async def fund_fn(d):
        return fs(4, 4000.0)
    am._set_entries_block("the morning live account check failed: x")
    try:
        r, clock, broker = _runner(fund_fn)
        await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
        sess = await store.get_session(KEY, DAY)
        assert sess["status"] == "skipped" and "morning live account check failed" in sess["reason"]
        assert broker.submits == [] and not r._manage_only     # never the manage-only exit
    finally:
        am._set_entries_block(None)


@pytest.mark.asyncio
async def test_a_blocked_morning_skips_todays_xsp_entry(monkeypatch):
    from dataclasses import replace
    from tests.test_iron_fly_sim import (D, P, FakeFeed, SimClock, TestExec, _clean, at,
                                         flat, make)
    await _clean()
    live(monkeypatch)
    am._set_entries_block("the morning live account check failed: x")
    try:
        clock = SimClock(at(D, 9, 0))
        feed = FakeFeed(clock, flat(600.0))
        runner = make(clock, feed, replace(P, entry_price_basis="mid"), equity=10_000,
                      executor=TestExec(feed, clock))
        s = await runner.run_session(D)
        assert s["status"] == "skipped" and "morning live account check failed" in s["reason"]
    finally:
        am._set_entries_block(None)
        await _clean()


def test_the_strategies_pause_ignores_the_entries_block(monkeypatch):
    """The block must never reach _entries_paused (the worker-exit path)."""
    import inspect as _inspect
    from app.strategies.iron_fly.strategy import IronFlyStrategy
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    for cls in (IronFlyStrategy, QqqCreditSpreadStrategy):
        assert "entries_block_reason" not in _inspect.getsource(cls._entries_paused)


@pytest.mark.asyncio
async def test_a_crash_in_the_morning_loop_blocks_entries(monkeypatch):
    from datetime import datetime
    from app.services import market
    live(monkeypatch)

    async def morning(engine=None, sleep=None):
        raise RuntimeError("bug")
    monkeypatch.setattr(am, "morning_recheck", morning)
    now = datetime(2026, 12, 22, 9, 0, tzinfo=market.ET)
    times = iter([now, now, now.replace(hour=9, minute=15)])
    calls = []

    async def sleep(s):
        calls.append(s)
        if len(calls) > 1:
            raise SystemExit
    try:
        with pytest.raises(SystemExit):
            await am.daily_recheck(now_fn=lambda: next(times, now), sleep=sleep)
        assert "crashed (RuntimeError)" in am.entries_block_reason()
    finally:
        am._set_entries_block(None)


@pytest.fixture
def light_startup(monkeypatch):
    from app import main
    from app.engine import trader_lock

    async def nothing():
        return None
    monkeypatch.setattr(main, "_startup_recovery", nothing)
    monkeypatch.setattr(main, "_resume_active_workers", nothing)
    monkeypatch.setenv(trader_lock.OPT_OUT_ENV, "off")
    yield main
    trader_lock.release()


def test_the_lifespan_runs_the_check_stamps_and_arms_the_recheck(monkeypatch, light_startup):
    from fastapi.testclient import TestClient
    from app.engine import trader_lock
    main = light_startup
    calls = []
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")            # only an armed process re-checks
    monkeypatch.delenv(trader_lock.OPT_OUT_ENV, raising=False)

    async def check(engine):
        calls.append("check")
        return None

    async def stamp(engine):
        calls.append("stamp")

    async def recheck(*a, **k):
        calls.append("recheck")
    monkeypatch.setattr(am, "startup_check", check)
    monkeypatch.setattr(am, "stamp_db", stamp)
    monkeypatch.setattr(am, "daily_recheck", recheck)
    with TestClient(main.app):
        pass
    assert calls[:3] == ["check", "stamp", "recheck"]


def test_a_refused_start_is_an_observer_with_one_alert(monkeypatch, light_startup):
    from fastapi.testclient import TestClient
    from app.engine import trader_lock
    main = light_startup
    alerts = []

    async def check(engine):
        return "live mode requires a password (ADR-0023)"

    async def send_alert(kind, msg, data=None):
        alerts.append(kind)
    monkeypatch.setattr(am, "startup_check", check)
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is False
        assert "trader_reason" not in client.get("/health").json()
        status = client.get("/api/system/status").json()
        assert "requires a password" in status["trader_reason"]
        r = client.post("/api/strategies/qqq_credit_spread/activate")
        assert r.status_code == 503 and "account mode check failed" in r.json()["detail"]
        assert trader_lock.forced()
    assert alerts == ["account_mode_check"]


def test_a_crashing_check_never_crash_loops(monkeypatch, light_startup):
    from fastapi.testclient import TestClient
    from app.engine import trader_lock
    main = light_startup

    async def check(engine):
        raise RuntimeError("bug")
    monkeypatch.setattr(am, "startup_check", check)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is False
        assert trader_lock.forced()


def test_a_paper_start_stamps_the_db(light_startup, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app.db.base import engine
    main = light_startup
    with TestClient(main.app):
        pass

    async def stamp():
        async with engine.connect() as c:
            return (await c.execute(text("SELECT value FROM app_meta WHERE key='mode'"))).scalar()
    assert asyncio.run(stamp()) == "paper"


@pytest.mark.asyncio
async def test_a_cap_of_zero_skips_both_strategies(monkeypatch):
    from tests.test_qqq_fund_sizing import PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store
    from tests.test_qqq_fund_sizing import DAY, KEY
    await _fresh_qqq_day()
    live(monkeypatch)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", 0)

    async def fund_fn(d):
        return fs(4, 4000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert broker.submits == [] and "cap is 0" in sess["reason"]


@pytest.mark.asyncio
async def test_an_xsp_cap_of_zero_skips(monkeypatch):
    from dataclasses import replace
    from tests.test_iron_fly_sim import (D, P, FakeFeed, SimClock, TestExec, _clean, at,
                                         flat, make)
    await _clean()
    live(monkeypatch)
    monkeypatch.setattr(get_settings(), "xsp_fly_max_flies", 0)
    try:
        clock = SimClock(at(D, 9, 0))
        feed = FakeFeed(clock, flat(600.0))
        runner = make(clock, feed, replace(P, entry_price_basis="mid"), equity=10_000,
                      executor=TestExec(feed, clock))
        s = await runner.run_session(D)
        assert s["status"] == "skipped" and "cap is 0" in s["reason"], s
    finally:
        await _clean()


@pytest.mark.asyncio
async def test_live_journal_lines_say_live(monkeypatch):
    from sqlalchemy import select
    from app.db.base import init_db, session_scope
    from app.db.models import LogEntry
    from app.services.journal import log_event
    await init_db()
    live(monkeypatch)
    await log_event("test live journal line 7f3a")
    async with session_scope() as db:
        msgs = (await db.execute(select(LogEntry.message).where(
            LogEntry.message.like("%test live journal line 7f3a%")))).scalars().all()
    assert msgs and all(m.startswith("[LIVE] ") for m in msgs)


@pytest.mark.asyncio
async def test_no_key_in_the_success_log_alert_or_reasons(monkeypatch, tmp_path, caplog):
    from app.engine import trader_lock
    caplog.set_level(logging.DEBUG)
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert await am.startup_check(engine) is None              # the success log line
    await engine.dispose()
    sent = []

    async def send_alert(kind, msg, data=None):
        sent.append(json.dumps([kind, msg, data]))
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    try:
        await am.refuse_trading("live keys: x")
        blobs = [caplog.text, *sent, trader_lock.detail(), json.dumps(trader_lock.health())]
    finally:
        trader_lock.release()
    f = tmp_path / ".env.live"
    f.write_text(f"{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}={SECRET}\n")
    f.chmod(0o644)
    monkeypatch.delenv(am.LIVE_KEY_ID)
    monkeypatch.delenv(am.LIVE_SECRET)
    monkeypatch.setattr(am, "live_file_path", lambda: f)
    am.reset()
    blobs.append(str(am.live_keys()[2]))
    for blob in blobs:
        assert KEY_ID not in blob and SECRET not in blob



# --- CODE REVIEWER round 2 on 6e72303 -------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failed_recheck_keeps_the_last_good_keys(monkeypatch, tmp_path):
    """Blocker 2 (round 2): the key file turns unreadable after startup - entries block,
    but every order path keeps the keys (Kill and closes work)."""
    f = tmp_path / ".env.live"
    f.write_text(f"{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}={SECRET}\n")
    f.chmod(0o600)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert am.live_keys_set()                              # startup: cached
    f.chmod(0o640)
    alerts = []

    async def send_alert(kind, msg, data=None):
        alerts.append(msg)

    async def sleep(s):
        pass
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    try:
        why = await am.morning_recheck(engine=object(), sleep=sleep)
        assert "chmod 600" in why and am.entries_block_reason()
        assert ac.configured() and ac.headers()["APCA-API-KEY-ID"] == KEY_ID
    finally:
        am._set_entries_block(None)


@pytest.mark.asyncio
async def test_a_crashed_morning_loop_alerts_once(monkeypatch):
    from datetime import datetime
    from app.services import market
    live(monkeypatch)
    alerts = []

    async def morning(engine=None, sleep=None):
        raise RuntimeError("bug")

    async def send_alert(kind, msg, data=None):
        alerts.append(msg)
    monkeypatch.setattr(am, "morning_recheck", morning)
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    now = datetime(2026, 12, 22, 9, 0, tzinfo=market.ET)
    calls = []

    async def sleep(s):
        calls.append(s)
        if len(calls) > 1:
            raise SystemExit
    try:
        with pytest.raises(SystemExit):
            await am.daily_recheck(now_fn=lambda: now.replace(hour=9, minute=15) if calls else now,
                                   sleep=sleep)
        assert len(alerts) == 1 and "crashed (RuntimeError)" in alerts[0]
    finally:
        am._set_entries_block(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("value, expected", [(True, True), (False, False), ("yes", False),
                                             (1, False), ("raise", False)])
@pytest.mark.parametrize("is_async", [False, True])
async def test_the_password_gate_counts_only_an_explicit_true(monkeypatch, value, expected, is_async):
    import sys
    import types
    mod = types.ModuleType("app.auth.session")

    def sync_fn():
        if value == "raise":
            raise RuntimeError("store unreadable")
        return value

    async def async_fn():
        return sync_fn()
    mod.password_is_set = async_fn if is_async else sync_fn
    monkeypatch.setitem(sys.modules, "app.auth.session", mod)
    import app.auth as auth_pkg
    monkeypatch.setattr(auth_pkg, "session", mod, raising=False)
    assert await am.password_is_set() is expected


@pytest.mark.asyncio
async def test_reads_refuse_a_host_that_isnt_the_modes(monkeypatch):
    """Paper keys never go to the live host (nor the reverse), for reads too."""
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    with pytest.raises(ac.PaperLockError, match="reads are locked"):
        await ac.request("GET", "/v2/account")


def test_the_key_file_must_be_a_regular_file_owned_by_this_user(monkeypatch, tmp_path):
    fifo = tmp_path / ".env.live"
    os.mkfifo(fifo, 0o600)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert "not a regular file" in am.live_keys()[2]          # and it never blocked (O_NONBLOCK)
    fifo.unlink()
    fifo.write_text(f"{am.LIVE_KEY_ID}={KEY_ID}\n{am.LIVE_SECRET}={SECRET}\n")
    fifo.chmod(0o600)
    real_uid = os.getuid()
    monkeypatch.setattr(am.os, "getuid", lambda: real_uid + 1)
    am.reset()
    assert "not owned by this user" in am.live_keys()[2]


def test_the_status_route_shows_the_entries_block_and_health_hides_the_mode(monkeypatch):
    import asyncio
    from app.main import health
    from app.routers.system import account_status
    live(monkeypatch)
    am._set_entries_block("the morning live account check failed: x")
    try:
        assert account_status()["entries_blocked"].startswith("the morning live account check")
        out = asyncio.run(health())
        assert "broker" not in out and "mode" not in out and "alpaca-live" not in json.dumps(out)
    finally:
        am._set_entries_block(None)


def test_live_wording_says_alpaca_live(monkeypatch):
    from app.broker import orders
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    from app.strategies.iron_fly.strategy import IronFlyStrategy
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    assert am.account_label() == "Alpaca paper"
    monkeypatch.setattr(get_settings(), "enable_live_orders", True)
    live(monkeypatch, keys=False)
    assert am.account_label() == "Alpaca LIVE"
    assert IronFlyStrategy().execution_label() == "Alpaca LIVE"
    assert QqqCreditSpreadStrategy().execution_label() == "Alpaca LIVE"
    assert AlpacaSpreadBroker("qqq_credit_spread").routing_block() == "Alpaca LIVE keys are not configured"
    assert AlpacaPort("xsp_iron_fly").routing_block() == "Alpaca LIVE keys are not configured"
    assert orders._no_keys_detail() == orders.LIVE_NO_KEYS_DETAIL
    assert "backend/.env.live" in QqqCreditSpreadStrategy().activation_block_reason()


@pytest.mark.asyncio
async def test_the_launcher_flag_must_be_exactly_1(monkeypatch, tmp_path):
    live(monkeypatch, launcher=False)
    monkeypatch.setenv("TS_LIVE_SERVICE", "true")
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert "only from the live service launcher" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_lowercase_paper_account_number_is_refused(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, {**GOOD, "account_number": "pa3abcdef"})
    engine = await _engine(tmp_path)
    assert "paper account" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_reduced_size_is_logged(monkeypatch, caplog):
    from tests.test_qqq_fund_sizing import PLAN, _runner, fs, run_until
    await _fresh_qqq_day()
    live(monkeypatch)

    async def fund_fn(d):
        return fs(40, 40000.0)
    caplog.set_level(logging.INFO)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert "QQQ size capped: 40 -> 1 spread(s)" in caplog.text
    from dataclasses import replace
    from tests.test_iron_fly_sim import (D, P, FakeFeed, SimClock, TestExec, _clean, at,
                                         flat, make)
    await _clean()
    caplog.set_level(logging.WARNING, logger="trading.iron_fly")
    try:
        clock = SimClock(at(D, 9, 0))
        feed = FakeFeed(clock, flat(600.0))
        runner = make(clock, feed, replace(P, entry_price_basis="mid"), equity=6_000,
                      executor=TestExec(feed, clock))
        await runner.run_session(D)
        assert "XSP size capped: 2 -> 1" in caplog.text
    finally:
        await _clean()


# --- CODE REVIEWER round 3 on b5861ea ----------------------------------------------------------
def _key_file(tmp_path, key_id, secret):
    f = tmp_path / ".env.live"
    f.write_text(f"{am.LIVE_KEY_ID}={key_id}\n{am.LIVE_SECRET}={secret}\n")
    f.chmod(0o600)
    return f


@pytest.mark.asyncio
async def test_rotated_bad_keys_at_recheck_keep_the_last_good_keys(monkeypatch, tmp_path):
    """Blocker (round 3): an edited key file that PARSES but fails the account check is never
    adopted - every try - so Kill and closes keep the keys validated at startup."""
    _key_file(tmp_path, KEY_ID, SECRET)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert ac.headers()["APCA-API-KEY-ID"] == KEY_ID              # startup's keys
    _key_file(tmp_path, "TYPOKEY", "TYPOSECRET")
    seen = []

    async def request(method, path, *, auth=None, **kw):
        seen.append((auth or ac.headers())["APCA-API-KEY-ID"])
        raise ac.AlpacaError(401, "unauthorized")
    monkeypatch.setattr(ac, "request", request)

    async def sleep(s):
        pass
    monkeypatch.setattr("app.services.alerts.send_alert", lambda *a, **k: _noop())
    try:
        why = await am.morning_recheck(engine=object(), sleep=sleep)
        assert "edited live keys failed the account check" in why and am.entries_block_reason()
        assert seen == ["TYPOKEY"] * 3                            # every try checked the NEW pair
        assert ac.headers()["APCA-API-KEY-ID"] == KEY_ID          # orders keep the good keys
    finally:
        am._set_entries_block(None)


async def _noop():
    return None


@pytest.mark.asyncio
async def test_rotated_good_keys_are_adopted_after_the_check(monkeypatch, tmp_path):
    _key_file(tmp_path, KEY_ID, SECRET)
    live(monkeypatch, keys=False, tmp_path=tmp_path)
    assert ac.headers()["APCA-API-KEY-ID"] == KEY_ID
    _key_file(tmp_path, "NEWKEY", "NEWSECRET")

    async def request(method, path, *, auth=None, **kw):
        return GOOD
    monkeypatch.setattr(ac, "request", request)

    async def check(engine):
        return None
    monkeypatch.setattr(am, "startup_check", check)
    monkeypatch.setattr(am, "_account_pin", am._fingerprint(GOOD))   # startup validated GOOD
    assert await am.morning_recheck(engine=object(), sleep=None) is None
    assert ac.headers() == {"APCA-API-KEY-ID": "NEWKEY", "APCA-API-SECRET-KEY": "NEWSECRET"}


def test_explicit_auth_is_for_reads_only():
    import asyncio
    with pytest.raises(ValueError):
        asyncio.run(ac.request("POST", "/v2/orders", auth={"APCA-API-KEY-ID": "x"}))


@pytest.mark.asyncio
async def test_the_status_refresher_never_sends_keys_to_a_mismatched_host(monkeypatch):
    import httpx
    from app.services import alpaca_status as svc
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PAPERKEY")
    monkeypatch.setattr(s, "apca_api_secret_key", "PAPERSECRET")
    monkeypatch.setattr(s, "apca_api_base_url", "https://api.alpaca.markets")

    def handler(req):
        raise AssertionError("no request to a mismatched host")
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(svc.httpx, "AsyncClient", factory)
    out = await svc.fetch_alpaca_status(force=True)
    assert out["status"] == "host_mismatch" and out["host_ok"] is False


def test_strategy_cards_say_live(monkeypatch):
    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    xsp, qqq = XspIronFlyStrategy(), QqqCreditSpreadStrategy()
    assert "Alpaca paper" in xsp.description and "Alpaca paper" in xsp.backtest_note
    assert "Alpaca PAPER" in qqq.description
    live(monkeypatch)
    for text in (xsp.description, xsp.backtest_note, qqq.description):
        assert "Alpaca LIVE" in text and "paper" not in text.lower().replace("paper_", "")


def test_settings_reason_names_the_account_check_when_forced():
    from app import settings_file
    from app.engine import trader_lock
    import os as _os
    old = _os.environ.get("TS_LIVE_SERVICE")
    _os.environ["TS_LIVE_SERVICE"] = "1"
    try:
        trader_lock.force_observer("account mode check failed (live mode): x")
        ok, why = settings_file.writes_allowed()
        assert not ok and "account mode check failed" in why and "another backend" not in why
    finally:
        trader_lock.release()
        if old is None:
            _os.environ.pop("TS_LIVE_SERVICE", None)
        else:
            _os.environ["TS_LIVE_SERVICE"] = old


def test_the_entries_block_is_bound_to_its_day(monkeypatch):
    from datetime import date
    am._set_entries_block("the morning live account check failed: x")
    try:
        assert am.entries_block_reason()
        monkeypatch.setattr(am, "_today_et", lambda: date(2099, 1, 2))
        assert am.entries_block_reason() is None                 # a later day: not carried over
    finally:
        am._set_entries_block(None)


def _labels(monkeypatch):
    """Every user-facing text that names the account, at its call site."""
    from app.broker import orders
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    s = get_settings()
    out = {}
    monkeypatch.setattr(s, "enable_live_orders", False)
    out["qqq routing off"] = AlpacaSpreadBroker("qqq_credit_spread").routing_block()
    out["xsp routing off"] = AlpacaPort("xsp_iron_fly").routing_block()
    out["qqq activation off"] = QqqCreditSpreadStrategy().activation_block_reason()
    out["qqq label off"] = QqqCreditSpreadStrategy().execution_label()
    monkeypatch.setattr(s, "enable_live_orders", True)
    monkeypatch.setattr(s, "apca_api_key_id", "")
    monkeypatch.setattr(s, "apca_api_secret_key", "")
    out["qqq keys"] = AlpacaSpreadBroker("qqq_credit_spread").routing_block()
    out["xsp keys"] = AlpacaPort("xsp_iron_fly").routing_block()
    out["qqq activation keys"] = QqqCreditSpreadStrategy().activation_block_reason()
    out["xsp label"] = XspIronFlyStrategy().execution_label()
    out["qqq label"] = QqqCreditSpreadStrategy().execution_label()
    out["orders no keys"] = orders._no_keys_detail()
    out["orders blocked"] = orders._blocked_detail()
    return out


def test_every_account_label_call_site_follows_the_mode(monkeypatch):
    paper = _labels(monkeypatch)
    for name, text in paper.items():
        assert "Alpaca LIVE" not in text, (name, text)
    am.reset()
    live(monkeypatch, keys=False)
    for name, text in _labels(monkeypatch).items():
        assert "paper" not in text.lower(), (name, text)


def test_the_order_log_tags_follow_the_mode(monkeypatch):
    import inspect as _inspect
    from app.broker import orders
    from app.strategies.qqq_credit_spread import broker
    from app.routers import system
    for mod in (orders, broker, system):
        src = _inspect.getsource(mod)
        assert "[ALPACA PAPER]" not in src and "ORDERS -> ALPACA PAPER" not in src, mod



# --- CODE REVIEWER round 4 on b1b3269: one account per process (and per live DB) -------------
OTHER = {**GOOD, "account_number": "598765432", "id": "other-account-uuid"}


@pytest.mark.asyncio
async def test_rotated_keys_for_a_different_live_account_are_not_adopted(monkeypatch, tmp_path):
    """Another ACTIVE, level-3 live account's keys pasted into .env.live: never adopted;
    the startup keys keep trading the original account; new entries are blocked."""
    _key_file(tmp_path, KEY_ID, SECRET)
    live(monkeypatch, keys=False, tmp_path=tmp_path)

    async def request(method, path, *, auth=None, **kw):
        return OTHER if auth and auth["APCA-API-KEY-ID"] == "OTHERKEY" else GOOD
    monkeypatch.setattr(ac, "request", request)
    engine = await _engine(tmp_path)
    assert await am.startup_check(engine) is None                   # pins GOOD's account
    _key_file(tmp_path, "OTHERKEY", "OTHERSECRET")
    monkeypatch.setattr("app.services.alerts.send_alert", lambda *a, **k: _noop())

    async def sleep(s):
        pass
    try:
        why = await am.morning_recheck(engine=engine, sleep=sleep)
        assert "reach a different Alpaca account" in why and am.entries_block_reason()
        assert ac.headers()["APCA-API-KEY-ID"] == KEY_ID
    finally:
        am._set_entries_block(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_live_db_refuses_keys_for_another_account(monkeypatch, tmp_path):
    """The live database is stamped with its account's fingerprint (never the number); a
    restart with another account's keys is refused."""
    from sqlalchemy import text
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert await am.startup_check(engine) is None
    await am.stamp_db(engine)
    async with engine.connect() as c:
        stored = (await c.execute(text("SELECT value FROM app_meta WHERE key='account'"))).scalar()
    assert stored == am._fingerprint(GOOD) and "512345678" not in stored
    am.reset()                                                       # a restart
    live(monkeypatch)
    _account(monkeypatch, OTHER)
    assert "different Alpaca account" in await am.startup_check(engine)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_process_never_switches_account_on_its_own_keys(monkeypatch, tmp_path):
    live(monkeypatch)
    _account(monkeypatch, GOOD)
    engine = await _engine(tmp_path)
    assert await am.startup_check(engine) is None
    _account(monkeypatch, OTHER)                                     # same keys, other account?
    assert "different Alpaca account" in await am.startup_check(engine)
    await engine.dispose()
