"""ADR-0025: the live caps, editable from the dashboard (login + real-money confirm)."""
from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.auth import session as auth
from app.broker import account_mode as am
from app.config import get_settings
from app.services import strategy_caps
from app.services.fund_allocation import fund_units as _REAL_FUND_UNITS

NY = ZoneInfo("America/New_York")
PASSWORD = "correct horse battery staple"
ORIGIN = {"Origin": "http://testserver"}
XSP, QQQ = "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "_SCRYPT_N", 2 ** 14)


@pytest.fixture(autouse=True)
def _any_cap(monkeypatch):
    """How caps are saved and read. QQQ's own most of 1 has its tests in
    test_qqq_strategy_list."""
    from app import qqq_keys
    monkeypatch.setattr(qqq_keys, "QQQ_MOST", None)


@pytest.fixture(scope="module", autouse=True)
def _tables():
    from app.db.base import init_db
    asyncio.run(init_db())


async def _wipe():
    from app.db.base import SessionLocal
    from app.db.models import IronFlySession, LogEntry, QqqSpreadSession, SettingsAudit, StrategyCap
    async with SessionLocal() as db:
        for model in (StrategyCap, SettingsAudit):
            await db.execute(delete(model))
        await db.execute(delete(IronFlySession).where(IronFlySession.strategy_key == XSP))
        await db.execute(delete(QqqSpreadSession).where(QqqSpreadSession.strategy_key == QQQ))
        await db.execute(delete(LogEntry).where(LogEntry.message.like("%cap %")))
        await db.commit()


@pytest.fixture(autouse=True)
def _clean_rows():
    asyncio.run(_wipe())
    yield
    asyncio.run(_wipe())


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake(kind, message, data=None):
        sent.append((kind, message, data))
    from app.services import alerts as mod
    monkeypatch.setattr(mod, "send_alert", fake)
    return sent


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(am, "mode", lambda: "live")
    from app.services import fund_allocation

    async def no_fund(key, day):
        return 3
    monkeypatch.setattr(fund_allocation, "fund_units", no_fund)
    monkeypatch.setattr(strategy_caps, "_now_et", lambda: datetime(2026, 12, 21, 9, 0, tzinfo=NY))


@pytest.fixture
def client(live):
    from app.main import app
    auth.set_password(PASSWORD)
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/session/login", json={"password": PASSWORD},
                  headers=ORIGIN).status_code == 204
    return c


def put(client, key, cap, expected, confirm=True, **headers):
    body = {"cap": cap, "expected_cap": expected}
    if confirm is not None:
        body["confirm_real_money"] = confirm
    return client.put(f"/api/strategies/{key}/cap", json=body, headers={**ORIGIN, **headers})


def audit_rows():
    async def read():
        from app.db.base import SessionLocal
        from app.db.models import SettingsAudit
        async with SessionLocal() as db:
            return (await db.execute(select(SettingsAudit).order_by(SettingsAudit.id))
                    ).scalars().all()
    return asyncio.run(read())


# --------------------------------------------------------------------------- the cap

def test_live_cap_is_the_saved_row_else_the_environment_else_1(monkeypatch, live):
    s = get_settings()
    monkeypatch.setattr(s, "xsp_fly_max_flies", None)
    am.set_db_caps({})
    assert am.strategy_cap(XSP) == 1
    monkeypatch.setattr(s, "xsp_fly_max_flies", 3)
    assert am.strategy_cap(XSP) == 3                       # the environment seeds it
    am.set_db_caps({XSP: 7})
    assert am.strategy_cap(XSP) == 7                       # the row wins, no ceiling
    am.set_db_caps({XSP: 0})
    assert am.strategy_cap(XSP) == 0
    assert am.capped(XSP, 5) == 0


def test_live_caps_never_read_size_to_zero(live):
    am.set_db_caps(None)
    assert am.strategy_cap(XSP) == 0 and am.strategy_cap(QQQ) == 0


def test_paper_ignores_the_table(monkeypatch):
    am.set_db_caps({XSP: 9, QQQ: 9})
    monkeypatch.setattr(get_settings(), "xsp_fly_max_flies", None)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", 2)
    assert am.strategy_cap(XSP) is None and am.strategy_cap(QQQ) == 2


@pytest.mark.asyncio
async def test_quantity_is_min_of_fund_sizing_and_cap(monkeypatch):
    """The snapshot sizes 5; a saved cap of 2 caps it, a cap of 50 doesn't raise it."""
    from app.db.base import SessionLocal
    from app.db.models import StrategyCap
    from app.services import fund_allocation as fa
    monkeypatch.setattr(am, "is_live", lambda: True)
    day = date(2026, 12, 21)

    async def snap(d):
        return {"equity": 50_000.0, "allocations": {XSP: {
            "percent": 50.0, "fund": 25_000.0, "position": 5, "unit": "fly", "per_unit": 5000}}}
    monkeypatch.setattr(fa, "snapshot_for", snap)
    for cap, want in ((2, 2), (50, 5), (0, 0)):
        async with SessionLocal() as db:
            await db.merge(StrategyCap(key=XSP, cap=cap))
            await db.commit()
        assert (await fa.fund_sizing(XSP, day)).position == want   # read fresh, no restart


# --------------------------------------------------------------------------- the routes

def test_get_shows_the_effective_cap(client):
    body = client.get(f"/api/strategies/{XSP}/cap").json()
    assert body["cap"] == 1 and body["source"] in ("default", "environment")
    assert body["mode"] == "live" and body["fund_units"] == 3
    assert body["applies"] == "today's entry" and body["unit"] == "flies per day"


def test_a_change_is_saved_audited_journaled_and_alerted(client, alerts):
    resp = put(client, XSP, 2, 1)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cap"] == 2 and body["source"] == "saved" and body["applies"] == "today's entry"
    assert am.strategy_cap(XSP) == 2
    rows = audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert (row.setting, row.old, row.new, row.fund_units, row.source) == (
        "cap.xsp_iron_fly", 1, 2, 3, "dashboard")
    sid = client.cookies.get(auth.COOKIE)
    assert row.session == auth._hash_id(sid)[:12] and sid not in row.session
    assert row.client == "testclient"
    assert alerts and alerts[0][0] == "strategy_cap" and "1 → 2" in alerts[0][1]

    async def journal():
        from app.db.base import SessionLocal
        from app.db.models import LogEntry
        async with SessionLocal() as db:
            return (await db.execute(select(LogEntry).where(
                LogEntry.message.like("%XSP fly cap 1 → 2%")))).scalars().all()
    assert asyncio.run(journal())
    history = client.get(f"/api/strategies/{XSP}/cap/history").json()
    assert history[0]["old"] == 1 and history[0]["new"] == 2
    assert history[0]["source"] == "dashboard" and "session" not in history[0]
    # times carry their UTC offset (SQLite returns them zone-less)
    assert history[0]["at"].endswith("+00:00")
    assert client.get(f"/api/strategies/{XSP}/cap").json()["updated_at"].endswith("+00:00")


def test_a_large_cap_and_zero_are_accepted(client, alerts):
    assert put(client, QQQ, 0, 1).json()["cap"] == 0
    assert put(client, QQQ, 10_000, 0).json()["cap"] == 10_000      # no ceiling


@pytest.mark.parametrize("cap", [2.0, "2", -1, True, None, 2.5])
def test_anything_but_a_whole_number_is_422(client, cap):
    assert put(client, XSP, cap, 1).status_code == 422
    assert audit_rows() == []


@pytest.mark.parametrize("confirm", [None, False, "true", 1])
def test_without_the_real_money_confirm_it_is_428(client, confirm):
    resp = put(client, XSP, 2, 1, confirm=confirm)
    assert resp.status_code in (428, 422)           # a non-bool confirm is a bad body
    if confirm in (None, False):
        assert resp.status_code == 428
    assert am.strategy_cap(XSP) == 1 and audit_rows() == []


def test_a_stale_expected_cap_is_409_with_the_current_value(client, alerts):
    assert put(client, XSP, 2, 1).status_code == 200
    resp = put(client, XSP, 5, 1)                   # another dashboard saw 1
    assert resp.status_code == 409 and resp.json()["cap"] == 2
    assert am.strategy_cap(XSP) == 2 and len(audit_rows()) == 1


def test_an_unchanged_value_writes_nothing(client, alerts):
    assert put(client, XSP, 1, 1).status_code == 200
    assert audit_rows() == [] and alerts == []


def test_unknown_strategy_is_404(client):
    assert put(client, "spy_put_spread", 2, 1).status_code == 404
    assert client.get("/api/strategies/spy_put_spread/cap").status_code == 404
    assert client.get("/api/strategies/spy_put_spread/cap/history").status_code == 404


def test_paper_refuses_a_change(alerts):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)    # paper, no password: open
    resp = c.put(f"/api/strategies/{XSP}/cap", headers=ORIGIN,
                 json={"cap": 2, "expected_cap": None, "confirm_real_money": True})
    assert resp.status_code == 400 and audit_rows() == []


def test_login_origin_and_tokens(client, live):
    from app.main import app
    anon = TestClient(app, raise_server_exceptions=False)
    assert put(anon, XSP, 2, 1).status_code == 401
    assert anon.get(f"/api/strategies/{XSP}/cap").status_code == 401
    assert put(client, XSP, 2, 1, Origin="http://evil.example").status_code == 403
    auth.install_token(auth.MONITOR_TOKEN_FILE)
    token = (auth.secrets_dir() / auth.MONITOR_TOKEN_FILE).read_text().strip()
    head = {auth.MONITOR_HEADER: token}
    # The monitor may READ the cap and its history (the PM, 12-23), never change it,
    # and its reads write no cache: the caps mirror is unchanged after them.
    am.set_db_caps({XSP: 3})
    for path in (f"/api/strategies/{XSP}/cap", f"/api/strategies/{XSP}/cap/history"):
        assert anon.get(path, headers=head).status_code == 200
    assert am.db_caps() == {XSP: 3}
    assert put(anon, XSP, 2, 1, **head).status_code == 403
    am.set_db_caps({})
    assert am.strategy_cap(XSP) == 1


def test_allowed_in_observer_mode(client, monkeypatch, alerts):
    from app.engine import trader_lock
    monkeypatch.setattr(trader_lock, "is_observer", lambda: True)
    assert client.post("/api/kill", headers=ORIGIN).status_code == 503     # still read-only
    assert put(client, XSP, 2, 1).status_code == 200


def test_a_save_elsewhere_reaches_this_process_at_the_next_sizing(live):
    """An observer's save (another process) lands in the table; this process reads it."""
    am.set_db_caps({})

    async def save_elsewhere():
        from app.db.base import SessionLocal
        from app.db.models import StrategyCap
        async with SessionLocal() as db:
            db.add(StrategyCap(key=QQQ, cap=4))
            await db.commit()
        await strategy_caps.refresh()
    asyncio.run(save_elsewhere())
    assert am.strategy_cap(QQQ) == 4


# --------------------------------------------------------------------------- applies

def _at(monkeypatch, y, m, d, hh, mm=0):
    monkeypatch.setattr(strategy_caps, "_now_et", lambda: datetime(y, m, d, hh, mm, tzinfo=NY))


async def _session(model_name, key, day, status, data=None):
    from app.db.base import SessionLocal
    from app.db import models
    model = getattr(models, model_name)
    fields = dict(strategy_key=key, session_date=day, status=status)
    if data is not None:
        fields["data"] = data
    async with SessionLocal() as db:
        db.add(model(**fields))
        await db.commit()


def test_applies_before_and_after_todays_entry(monkeypatch, live):
    day = date(2026, 12, 21)                     # a Monday
    _at(monkeypatch, 2026, 12, 21, 9, 0)
    assert asyncio.run(strategy_caps.applies(XSP)) == "today's entry"
    am.note_entry_sized(XSP, day)                # the runner fixed today's quantity
    assert asyncio.run(strategy_caps.applies(XSP)) == "next entry"
    assert asyncio.run(strategy_caps.applies(QQQ)) == "today's entry"
    asyncio.run(_session("QqqSpreadSession", QQQ, day, "pending"))
    assert asyncio.run(strategy_caps.applies(QQQ)) == "today's entry"


def test_applies_follows_the_session_state(monkeypatch, live):
    day = date(2026, 12, 21)
    _at(monkeypatch, 2026, 12, 21, 10, 0)
    asyncio.run(_session("IronFlySession", XSP, day, "waiting"))
    assert asyncio.run(strategy_caps.applies(XSP)) == "today's entry"   # re-planned each try
    asyncio.run(_wipe())
    asyncio.run(_session("IronFlySession", XSP, day, "entering"))
    assert asyncio.run(strategy_caps.applies(XSP)) == "next entry"
    asyncio.run(_session("QqqSpreadSession", QQQ, day, "pending", {"entry_waiting": True}))
    assert asyncio.run(strategy_caps.applies(QQQ)) == "next entry"      # sized, waiting bars
    asyncio.run(_wipe())
    asyncio.run(_session("QqqSpreadSession", QQQ, day, "skipped"))
    assert asyncio.run(strategy_caps.applies(QQQ)) == "next entry"


def test_applies_after_the_close_and_on_a_weekend(monkeypatch, live):
    _at(monkeypatch, 2026, 12, 21, 16, 5)
    assert asyncio.run(strategy_caps.applies(XSP)) == "next entry"
    _at(monkeypatch, 2026, 12, 19, 9, 0)         # Saturday
    assert asyncio.run(strategy_caps.applies(QQQ)) == "next entry"


def test_the_put_response_says_when_it_applies(client, monkeypatch, alerts):
    am.note_entry_sized(XSP, date(2026, 12, 21))
    assert put(client, XSP, 2, 1).json()["applies"] == "next entry"


# --------------------------------------------------------------------------- no resize

def test_the_cap_is_applied_only_where_an_entry_is_sized():
    """capped()/strategy_cap() are called only at entry sizing (and the read-only
    preview), never in the manage, re-center, walk, resend or close paths."""
    app_dir = Path(am.__file__).resolve().parents[1]
    allowed = {
        "services/fund_allocation.py", "broker/account_mode.py",
        "strategies/iron_fly/runner.py", "strategies/qqq_credit_spread/runner.py",
        "routers/strategy_caps.py", "services/strategy_caps.py",
        "services/qqq_pair.py",                             # display only
        "strategies/qqq_range_edge/strategy.py",            # the switch's refusal at cap 0
    }
    seen = {}
    for path in app_dir.rglob("*.py"):
        rel = str(path.relative_to(app_dir))
        hits = re.findall(r"\b(capped|strategy_cap)\(", path.read_text())
        if hits:
            seen[rel] = len(hits)
    assert set(seen) <= allowed, seen
    assert seen["strategies/iron_fly/runner.py"] == 1           # in _plan, before "entering"
    assert seen["strategies/qqq_credit_spread/runner.py"] == 1  # in do_entry, once


@pytest.mark.asyncio
async def test_lowering_to_zero_never_touches_an_open_qqq_spread(monkeypatch):
    from tests.test_live_mode import _fresh_qqq_day
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store
    await _fresh_qqq_day()
    monkeypatch.setattr(am, "is_live", lambda: True)
    am.set_db_caps({QQQ: 2})

    async def fund_fn(d):
        return fs(5, 5000.0)
    monkeypatch.setattr(strategy_caps, "refresh", _keep)       # the test sets the mirror
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    entry_orders = list(broker.submits)
    assert entry_orders and {o["qty"] for o in entry_orders} == {2}
    before = await store.get_session(KEY, DAY)
    am.set_db_caps({QQQ: 0})                                   # lowered to 0 while open
    await run_until(r, clock, PLAN.entry + timedelta(minutes=60))
    after = await store.get_session(KEY, DAY)
    assert broker.submits[:len(entry_orders)] == entry_orders
    assert all(o["qty"] == 2 for o in broker.submits)          # nothing resized
    assert after["status"] == before["status"]                 # still held, not closed


async def _keep():
    return am.db_caps()


# --------------------------------------------------------------------------- archive copy

def _make_backup(path: Path) -> None:
    from sqlalchemy import create_engine
    from app.db.base import Base
    import app.db.models  # noqa: F401
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    with sqlite3.connect(path) as c:
        c.executemany("INSERT INTO market_bars_1m (symbol, time, open, high, low, close, volume)"
                      " VALUES (?, ?, 1, 2, 0.5, 1.5, 100)",
                      [("QQQ", 1_700_000_000 + 60 * i) for i in range(50)])
        c.execute("INSERT INTO minute_archive_symbols (symbol) VALUES ('QQQ')")
        # trading history in the backup: it must never reach the live database
        c.execute("INSERT INTO fund_snapshots (session_date, equity, allocations, source, taken_at) "
                  "VALUES ('2026-12-18', 1, '{}', 'x', '2026-12-18 14:30:00')")


def test_the_chart_history_copy_keeps_a_fresh_live_db(tmp_path, monkeypatch):
    """SM copies the two archive tables from the trading.db backup into a fresh
    trading-live.db before its first start: the live startup check still accepts it."""
    from scripts import copy_chart_history as cli
    backup, live_db = tmp_path / "trading.db.bak", tmp_path / "trading-live.db"
    _make_backup(backup)
    before = backup.read_bytes()
    assert cli.main(["--source", str(backup), "--dest", str(live_db)]) == 0     # dry run
    assert not live_db.exists()
    assert cli.main(["--source", str(backup), "--dest", str(live_db), "--copy"]) == 0
    assert backup.read_bytes() == before                       # the source is untouched
    with sqlite3.connect(live_db) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == set(cli.TABLES)
        assert c.execute("SELECT COUNT(*) FROM market_bars_1m").fetchone()[0] == 50
        pk = [r[1] for r in c.execute("PRAGMA table_info(market_bars_1m)") if r[5]]
        assert pk == ["symbol", "time"]                        # the original keys
    monkeypatch.setenv("ALPACA_ACCOUNT_MODE", "live")
    from sqlalchemy.ext.asyncio import create_async_engine
    engine = create_async_engine(f"sqlite+aiosqlite:///{live_db}")
    try:
        assert asyncio.run(am.db_stamp_problem(engine)) is None
    finally:
        asyncio.run(engine.dispose())
    # a second run refuses: the tables already have rows
    assert cli.main(["--source", str(backup), "--dest", str(live_db), "--copy"]) == 2


def test_the_copy_refuses_a_destination_with_trade_history(tmp_path):
    from scripts import copy_chart_history as cli
    backup, dest = tmp_path / "trading.db.bak", tmp_path / "trading-live.db"
    _make_backup(backup)
    _make_backup(dest)                                          # e.g. the paper DB itself
    with sqlite3.connect(dest) as c:
        c.execute("DELETE FROM market_bars_1m")
        c.execute("DELETE FROM minute_archive_symbols")
        c.execute("INSERT INTO fund_snapshots (session_date, equity, allocations, source, taken_at) "
                  "VALUES ('2026-12-21', 1, '{}', 'x', '2026-12-21 14:30:00')")
    assert cli.main(["--source", str(backup), "--dest", str(dest), "--copy"]) == 2
    assert cli.main(["--source", str(backup), "--dest", str(backup), "--copy"]) == 2


@pytest.mark.asyncio
async def test_a_resumed_qqq_wait_never_trades_more_than_it_first_sized(monkeypatch):
    """After a restart mid-wait, do_entry re-sizes: a cap raised meanwhile must not raise
    today's quantity (the dashboard said "next entry"); a lower still applies."""
    from tests.test_live_mode import _fresh_qqq_day
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store
    for cap, want in ((5, 2), (1, 1)):
        await _fresh_qqq_day()
        monkeypatch.setattr(am, "is_live", lambda: True)
        monkeypatch.setattr(strategy_caps, "refresh", _keep)
        am.set_db_caps({QQQ: cap})
        await store.create_session(KEY, DAY, data={"entry_waiting": True, "sized_qty": 2})

        async def fund_fn(d):
            return fs(5, 5000.0)
        r, clock, broker = _runner(fund_fn)
        await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
        assert broker.submits and {o["qty"] for o in broker.submits} == {want}, cap


def test_paper_checks_the_confirm_first(monkeypatch):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    resp = c.put(f"/api/strategies/{XSP}/cap", headers=ORIGIN, json={"cap": 2})
    assert resp.status_code == 428


# --------------------------------------------------------------------------- review round 2

async def _db_row(key):
    from app.db.base import SessionLocal
    from app.db.models import StrategyCap
    async with SessionLocal() as db:
        row = await db.get(StrategyCap, key)
        return None if row is None else row.cap


async def _set_row(key, cap):
    from app.db.base import SessionLocal
    from app.db.models import StrategyCap
    async with SessionLocal() as db:
        await db.merge(StrategyCap(key=key, cap=cap))
        await db.commit()


def _stale_first_refresh(monkeypatch, mirror):
    """The first refresh in set_cap sees a stale mirror (another process wrote since):
    only the database can catch the race."""
    real = strategy_caps.refresh
    calls = {"n": 0}

    async def refresh():
        calls["n"] += 1
        if calls["n"] == 1:
            am.set_db_caps(mirror)
            return mirror
        return await real()
    monkeypatch.setattr(strategy_caps, "refresh", refresh)


def test_a_concurrent_change_in_another_process_is_409_not_a_second_win(monkeypatch, live,
                                                                       alerts):
    asyncio.run(_set_row(XSP, 3))                  # the other process saved 1 -> 3
    _stale_first_refresh(monkeypatch, {XSP: 1})
    with pytest.raises(strategy_caps.CapConflict) as exc:
        asyncio.run(strategy_caps.set_cap(XSP, 2, 1, session="", client="", fund_units=None))
    assert exc.value.current == 3
    assert asyncio.run(_db_row(XSP)) == 3 and audit_rows() == []


def test_a_concurrent_first_save_is_409_not_a_500(monkeypatch, live, alerts):
    asyncio.run(_set_row(QQQ, 4))                  # the other process inserted first
    _stale_first_refresh(monkeypatch, {})
    with pytest.raises(strategy_caps.CapConflict) as exc:
        asyncio.run(strategy_caps.set_cap(QQQ, 2, 1, session="", client="", fund_units=None))
    assert exc.value.current == 4
    assert asyncio.run(_db_row(QQQ)) == 4 and audit_rows() == []


def test_the_cap_and_its_audit_row_are_one_transaction(monkeypatch, live, alerts):
    from app.db import models

    class Broken(models.SettingsAudit):
        __abstract__ = True

        def __init__(self, *a, **k):
            raise RuntimeError("the audit insert failed")
    monkeypatch.setattr(models, "SettingsAudit", Broken)
    with pytest.raises(RuntimeError):
        asyncio.run(strategy_caps.set_cap(XSP, 2, 1, session="", client="", fund_units=None))
    monkeypatch.undo()
    assert asyncio.run(_db_row(XSP)) is None       # no cap without its audit row
    assert alerts == []


def test_a_cap_beyond_sql_integer_is_422_not_a_500(client):
    assert put(client, XSP, 10 ** 20, 1).status_code == 422
    assert put(client, XSP, 2 ** 63 - 1, 1).status_code == 200      # the storage limit


def test_a_422_is_logged_and_says_what_to_send(client, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="app.routers.strategy_caps"):
        resp = put(client, XSP, "2", 1)
    assert resp.status_code == 422 and "whole number" in resp.json()["detail"]
    assert "invalid body" in caplog.text


def test_applies_uses_a_half_days_early_close(monkeypatch, live):
    from app.services import market
    close = datetime(2026, 11, 27, 13, 0, tzinfo=NY)
    monkeypatch.setattr(market, "regular_session_close", lambda d: close)
    _at(monkeypatch, 2026, 11, 27, 13, 30)
    assert asyncio.run(strategy_caps.applies(XSP)) == "next entry"
    _at(monkeypatch, 2026, 11, 27, 9, 0)
    assert asyncio.run(strategy_caps.applies(XSP)) == "today's entry"


def test_the_copy_lists_the_same_history_tables_as_the_startup_check():
    from scripts import copy_chart_history as cli
    assert cli.HISTORY == am._HISTORY_TABLES


def test_the_copy_refuses_while_a_backend_holds_the_live_db(tmp_path):
    import fcntl
    import os
    from scripts import copy_chart_history as cli
    backup, live_db = tmp_path / "trading.db.bak", tmp_path / "trading-live.db"
    _make_backup(backup)
    fd = os.open(os.path.realpath(live_db) + ".trader.lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)            # the "running service"
    try:
        assert cli.main(["--source", str(backup), "--dest", str(live_db), "--copy"]) == 2
        assert not live_db.exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert cli.main(["--source", str(backup), "--dest", str(live_db), "--copy"]) == 0


# --------------------------------------------------------------------------- review round 3

def test_the_integer_bounds_are_exact(client):
    assert put(client, XSP, 2 ** 63, 1).status_code == 422              # M11
    assert put(client, XSP, 2, 2 ** 63).status_code == 422              # M12


def test_applies_at_exactly_the_close_is_next_entry(monkeypatch, live):    # M16
    from app.services import market
    close = datetime(2026, 12, 21, 16, 0, tzinfo=NY)
    monkeypatch.setattr(market, "regular_session_close", lambda d: close)
    _at(monkeypatch, 2026, 12, 21, 16, 0)
    assert asyncio.run(strategy_caps.applies(XSP)) == "next entry"


def test_the_copy_releases_the_lock_and_needs_the_folder(tmp_path):        # M18
    import fcntl
    import os
    from scripts import copy_chart_history as cli
    backup, live_db = tmp_path / "trading.db.bak", tmp_path / "trading-live.db"
    _make_backup(backup)
    assert cli.main(["--source", str(backup), "--dest", str(live_db), "--copy"]) == 0
    fd = os.open(os.path.realpath(live_db) + ".trader.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)                  # free again
    finally:
        os.close(fd)
    assert cli.main(["--source", str(backup), "--dest",
                     str(tmp_path / "missing" / "trading-live.db")]) == 2


def test_an_integrity_error_that_is_not_a_race_is_an_error(monkeypatch, live, alerts,
                                                           caplog):
    """An IntegrityError while the cap is still what the user expected is a real failure
    (logged, a 500), not a 409 "changed meanwhile"."""
    from sqlalchemy.exc import IntegrityError
    from app.db import models

    class Clash(models.SettingsAudit):
        __abstract__ = True

        def __init__(self, *a, **k):
            raise IntegrityError("INSERT", {}, Exception("constraint"))
    monkeypatch.setattr(models, "SettingsAudit", Clash)
    with pytest.raises(IntegrityError):
        asyncio.run(strategy_caps.set_cap(XSP, 2, 1, session="", client="", fund_units=None))
    monkeypatch.undo()
    assert "failed" in caplog.text and asyncio.run(_db_row(XSP)) is None



def test_a_monitor_read_never_writes_the_caps_mirror_or_the_equity_cache(client, live,
                                                                          monkeypatch):
    """The cap view under the monitor token computes from the rows it reads, without
    updating account_mode's mirror; the equity preview isn't cached either."""
    from app.services import fund_allocation as fa
    asyncio.run(_set_row(XSP, 4))                       # saved in the DB
    am.set_db_caps({XSP: 9})                            # the mirror: stale on purpose
    monkeypatch.setattr(fa, "_equity_cache", None)

    async def equity():
        return 50_000.0
    monkeypatch.setattr(fa, "read_equity", equity)
    monkeypatch.setattr(fa, "fund_units", _REAL_FUND_UNITS)
    auth.install_token(auth.MONITOR_TOKEN_FILE)
    token = (auth.secrets_dir() / auth.MONITOR_TOKEN_FILE).read_text().strip()
    from app.main import app
    body = TestClient(app).get(f"/api/strategies/{XSP}/cap",
                               headers={auth.MONITOR_HEADER: token}).json()
    assert body["cap"] == 4                             # what the DB says
    assert am.db_caps() == {XSP: 9}                     # the mirror untouched
    assert fa._equity_cache is None                     # no cache fill
    client.get(f"/api/strategies/{XSP}/cap")            # a normal login read refreshes it
    assert am.db_caps() == {XSP: 4}


def test_the_monitor_gets_defaults_not_500_without_the_caps_tables(client, live, monkeypatch):
    """Display-only: with the tables missing (the monitor creates none), /cap and
    /cap/history answer the default cap and an empty history."""
    from sqlalchemy import text
    from app.db.base import engine

    async def drop():
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS settings_audit"))
            await conn.execute(text("DROP TABLE IF EXISTS strategy_caps"))
    asyncio.run(drop())
    am.set_db_caps({XSP: 2})                              # the mirror set, tables gone
    auth.install_token(auth.MONITOR_TOKEN_FILE)
    token = (auth.secrets_dir() / auth.MONITOR_TOKEN_FILE).read_text().strip()
    head = {auth.MONITOR_HEADER: token}
    from app.main import app
    anon = TestClient(app, raise_server_exceptions=False)
    try:
        cap = anon.get(f"/api/strategies/{XSP}/cap", headers=head)
        hist = anon.get(f"/api/strategies/{XSP}/cap/history", headers=head)
        assert cap.status_code == 200 and hist.status_code == 200
        assert hist.json() == []
        assert am.db_caps() == {XSP: 2}                   # still never written
    finally:
        from app.db.base import init_db
        strategy_caps.reset_state()
        asyncio.run(init_db())                            # put the tables back
