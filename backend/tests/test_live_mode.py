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


def live(monkeypatch, keys=True, tmp_path=None):
    """Live mode, independent of any backend/.env: APCA_API_BASE_URL counts as unset."""
    s = get_settings()
    monkeypatch.setattr(s, "__pydantic_fields_set__",
                        set(s.model_fields_set) - {"apca_api_base_url"})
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


def test_unset_is_paper_exactly_as_before(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    assert ac.base_url() == "https://paper-api.alpaca.markets"
    assert ac.trading_base() == "https://paper-api.alpaca.markets"
    monkeypatch.setattr(s, "apca_api_base_url", "https://api.alpaca.markets")
    with pytest.raises(ac.PaperLockError, match="paper-api.alpaca.markets"):
        ac.trading_base()
    assert am.strategy_cap("xsp_iron_fly") is None and am.strategy_cap("qqq_credit_spread") is None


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
        "equity": "12000"}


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
async def test_the_daily_recheck_refuses_when_the_morning_check_fails(monkeypatch):
    from datetime import datetime
    from app.services import market
    live(monkeypatch)
    reasons = []

    async def check(engine):
        return "the live account read failed"

    async def refuse(why):
        reasons.append(why)
        raise SystemExit                         # stop the loop after one morning
    monkeypatch.setattr(am, "startup_check", check)
    monkeypatch.setattr(am, "refuse_trading", refuse)
    now = datetime(2026, 12, 22, 9, 0, tzinfo=market.ET)        # a Tuesday
    times = iter([now, now, now.replace(hour=9, minute=15)])
    slept = []

    async def sleep(s):
        slept.append(s)
    with pytest.raises(SystemExit):
        await am.daily_recheck(now_fn=lambda: next(times), sleep=sleep)
    assert slept == [900.0] and reasons == ["the live account read failed"]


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
async def test_qqq_without_a_fund_snapshot_is_capped_too(monkeypatch):
    from tests.test_qqq_fund_sizing import PLAN, _runner, run_until
    await _fresh_qqq_day()
    live(monkeypatch)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", 2)
    r, clock, broker = _runner(None, max_contracts=5)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert {s["qty"] for s in broker.submits} == {2}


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
