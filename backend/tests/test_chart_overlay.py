"""GET /api/chart/strategy-overlay (ADR-0028): contract shape, mapping, P&L parity with
live_positions, the cache, and access (login only; the monitor token is refused)."""
from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.auth import session as auth
from app.routers import chart
from app.services import strategy_positions
from app.strategies.registry import get_strategy
from tests.test_app_login import ORIGIN, PASSWORD, _token, login

ET = strategy_positions.ET
AS_OF = datetime(2026, 12, 28, 11, 0, tzinfo=ET)
QQQ, XSP = "qqq_credit_spread", "xsp_iron_fly"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    chart._cache.clear()
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: AS_OF)
    yield
    chart._cache.clear()


def _session(monkeypatch, key, session):
    async def read(today):
        return session
    monkeypatch.setattr(get_strategy(key), "chart_session", read)


def _positions(monkeypatch, snaps):
    calls = []

    async def live(strat, as_of):
        calls.append((strat.key, as_of))
        snap = snaps[strat.key]
        if isinstance(snap, Exception):
            raise snap
        return snap
    monkeypatch.setattr(strategy_positions, "live_positions", live)
    return calls


def test_the_strategies_declare_their_chart_symbols():
    assert get_strategy(QQQ).chart_symbols == ("QQQ",)
    assert get_strategy(XSP).chart_symbols == ("XSP",)


@pytest.mark.parametrize("symbol", ["SPX", "SPY", "AAPL"])
def test_a_symbol_no_strategy_overlays_returns_an_empty_list(symbol):
    body = asyncio.run(chart.overlay(symbol))
    assert body["symbol"] == symbol and body["strategies"] == []
    assert body["as_of"].endswith("Z")


def _mains(body):
    """Main's part of the QQQ chart. Range-edge is there too, after it, with its own day."""
    item, edge = body["strategies"]
    assert (edge["key"], edge["state"], edge["pnl"]) == ("qqq_range_edge", "no_position", None)
    return item


def test_no_session_today_is_no_position(monkeypatch):
    _session(monkeypatch, QQQ, None)
    calls = _positions(monkeypatch, {})
    item = _mains(asyncio.run(chart.overlay("QQQ")))
    assert item == {"key": QQQ, "name": get_strategy(QQQ).name, "state": "no_position",
                    "day": "2026-12-28", "entry_time": None,
                    "close_time": "2026-12-28T21:00:00Z", "banner": None, "pnl": None,
                    "lines": [],
                    "series": []}
    assert calls == []                                   # no positions read


def test_open_pnl_is_live_positions_part_by_part(monkeypatch):
    entry = datetime(2026, 12, 28, 10, 30, 12, tzinfo=ET)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": entry})
    snap = {"positions": [{"symbol": "Q1"}], "unrealized_pnl": 12.5, "realized_pnl": -0.32,
            "approximate": False}
    calls = _positions(monkeypatch, {QQQ: snap})
    body = asyncio.run(chart.overlay("QQQ"))
    item = _mains(body)
    assert calls == [(QQQ, AS_OF)]                       # the same as_of as the response
    assert body["as_of"] == "2026-12-28T16:00:00Z"
    assert item["state"] == "open" and item["entry_time"] == "2026-12-28T15:30:12Z"
    assert item["pnl"] == {"open": 12.5, "realized": -0.32, "total": 12.18,
                           "approximate": False, "provisional": False, "reason": None}
    assert item["pnl"]["open"] == snap["unrealized_pnl"]
    assert item["pnl"]["realized"] == snap["realized_pnl"]


def test_an_unknown_part_makes_the_total_null_with_the_reason(monkeypatch):
    _session(monkeypatch, XSP, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {XSP: {"positions": [{"symbol": "X"}], "unrealized_pnl": None,
                                   "realized_pnl": 0.0, "approximate": False}})
    pnl = asyncio.run(chart.overlay("XSP"))["strategies"][0]["pnl"]
    assert pnl["total"] is None and pnl["open"] is None and "no usable mark" in pnl["reason"]


def test_an_approximate_total_carries_its_reason(monkeypatch):
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: {"positions": [{"symbol": "Q1"}], "unrealized_pnl": -4.0,
                                   "realized_pnl": 0.0, "approximate": True,
                                   "approximate_reason": "Q1 at its last mark 1.10"}})
    pnl = asyncio.run(chart.overlay("QQQ"))["strategies"][0]["pnl"]
    assert pnl == {"open": -4.0, "realized": 0.0, "total": -4.0, "approximate": True,
                   "provisional": False, "reason": "Q1 at its last mark 1.10"}


def test_a_positions_failure_never_raises(monkeypatch):
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: RuntimeError("boom")})
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["state"] == "open" and item["pnl"]["total"] is None
    assert item["pnl"]["reason"] == "Positions unavailable"


def test_lines_come_from_the_strategy_hook(monkeypatch):
    session = {"state": "open", "entry_time": None, "short": 520.0}
    _session(monkeypatch, QQQ, session)
    _positions(monkeypatch, {QQQ: {"positions": [], "unrealized_pnl": 0.0,
                                   "realized_pnl": 0.0, "approximate": False}})
    seen = []

    async def lines(sess):
        seen.append(sess)
        return [{"price": 520.0, "kind": "short", "label": "Short 520 P"}]
    monkeypatch.setattr(get_strategy(QQQ), "chart_overlay", lines)
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["lines"] == [{"price": 520.0, "kind": "short", "label": "Short 520 P"}]
    assert seen == [session]


def _default(monkeypatch, status, now):
    from app.strategies import base
    from app.services import market
    strat = get_strategy(QQQ)

    async def today(day):
        return {"status": status, "reason": "", "realized_pnl": None} if status else None
    monkeypatch.setattr(strat, "session_today", today)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(base, "datetime", Clock, raising=False)
    import datetime as dt_mod
    monkeypatch.setattr(dt_mod, "datetime", Clock)
    return asyncio.run(base.BaseStrategy.chart_session(strat, now.date()))


@pytest.mark.parametrize("status,at,want", [
    (None, (11, 0), None),
    ("pending", (11, 0), None),            # a data wait before any order: no flat $0 rows
    ("waiting", (11, 0), None),
    ("failed", (11, 0), None),
    ("open", (11, 0), "open"),
    ("open", (16, 1), "expiring"),         # after the close, before booking
    ("error", (11, 0), "open"),            # legs may still be open: follow the clock
    ("error", (16, 1), "expiring"),
    ("expiry_pending", (16, 1), "expiring"),
    ("closed", (16, 1), "settled"),
    ("settled", (11, 0), "settled"),
])
def test_the_default_session_mapping(monkeypatch, status, at, want):
    now = datetime(2026, 12, 28, *at, tzinfo=ET)
    got = _default(monkeypatch, status, now)
    assert (got or {}).get("state") == want


def test_the_default_mapping_closes_at_13_on_a_half_day(monkeypatch):
    assert _default(monkeypatch, "open", datetime(2026, 12, 24, 13, 1, tzinfo=ET)
                    )["state"] == "expiring"
    assert _default(monkeypatch, "open", datetime(2026, 12, 24, 12, 59, tzinfo=ET)
                    )["state"] == "open"


def test_the_response_is_cached_for_5_seconds(monkeypatch):
    reads = []

    async def overlay(symbol):
        reads.append(symbol)
        return {"symbol": symbol, "as_of": "x", "strategies": []}
    monkeypatch.setattr(chart, "overlay", overlay)
    now = [100.0]
    monkeypatch.setattr(chart.time, "monotonic", lambda: now[0])
    asyncio.run(chart.strategy_overlay("qqq"))
    asyncio.run(chart.strategy_overlay("QQQ"))
    assert reads == ["QQQ"]
    now[0] += 5.1
    asyncio.run(chart.strategy_overlay("QQQ"))
    assert reads == ["QQQ", "QQQ"]


def test_login_only_401_without_a_session_403_with_the_monitor_token(monkeypatch):
    from app.main import app
    from app.db.base import init_db
    asyncio.run(init_db())
    auth.set_password(PASSWORD)
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(chart, "overlay",
                        lambda symbol: asyncio.sleep(0, {"symbol": symbol, "as_of": "x",
                                                         "strategies": []}))
    url = "/api/chart/strategy-overlay?symbol=SPX"
    assert client.get(url).status_code == 401
    head = {auth.MONITOR_HEADER: _token(auth.MONITOR_TOKEN_FILE)}
    assert client.get(url, headers=head).status_code == 403
    assert login(client).status_code == 204
    resp = client.get(url, headers=ORIGIN)
    assert resp.status_code == 200 and resp.json()["strategies"] == []
    assert client.get("/api/chart/strategy-overlay?symbol=$$", headers=ORIGIN
                      ).status_code == 400


def test_expiring_carries_provisional_banner_and_the_strategys_close(monkeypatch):
    half_close = datetime(2026, 12, 28, 13, 0, tzinfo=ET)
    _session(monkeypatch, QQQ, {"state": "expiring", "entry_time": None, "banner": "pin",
                                "close_time": half_close})
    _positions(monkeypatch, {QQQ: {"positions": [{"symbol": "Q1"}], "unrealized_pnl": 0.0,
                                   "realized_pnl": -180.0, "approximate": False,
                                   "pnl_status": "provisional"}})
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["state"] == "expiring" and item["banner"] == "pin"
    assert item["close_time"] == "2026-12-28T18:00:00Z"
    assert item["pnl"]["provisional"] is True and item["pnl"]["total"] == -180.0


# --- pnl_samples and the sampler (ADR-0028 §3) ---

@pytest.fixture
def db(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    from app.db import base
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/pnl.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    from app.services import chart_overlay
    monkeypatch.setattr(chart_overlay, "_pruned_on", None)
    yield
    asyncio.run(engine.dispose())


def _rows():
    from sqlalchemy import select
    from app.db.base import session_scope
    from app.db.models import PnlSample

    async def go():
        async with session_scope() as s:
            return (await s.scalars(select(PnlSample).order_by(PnlSample.t))).all()
    return asyncio.run(go())


def _only(monkeypatch, key):
    from app.services import chart_overlay
    from app.strategies import registry
    monkeypatch.setattr(registry, "list_strategies", lambda: [get_strategy(key)])
    return chart_overlay


OPEN_SNAP = {"positions": [{"symbol": "Q1"}], "unrealized_pnl": 7.0, "realized_pnl": -0.5,
             "approximate": False}


def test_the_sampler_writes_at_most_one_row_a_minute(db, monkeypatch):
    co = _only(monkeypatch, QQQ)
    entry = datetime(2026, 12, 28, 10, 30, tzinfo=ET)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": entry})
    _positions(monkeypatch, {QQQ: OPEN_SNAP})
    t = datetime(2026, 12, 28, 11, 0, 5, tzinfo=ET)
    asyncio.run(co.sample_once(t))
    asyncio.run(co.sample_once(t.replace(second=40)))           # same minute
    asyncio.run(co.sample_once(t.replace(minute=1)))
    rows = _rows()
    assert [(r.open, r.realized, r.total, r.approximate) for r in rows] == \
        [(7.0, -0.5, 6.5, False)] * 2
    assert rows[0].session_date.isoformat() == "2026-12-28"


def test_no_sample_before_entry_after_the_close_or_without_a_position(db, monkeypatch):
    co = _only(monkeypatch, QQQ)
    entry = datetime(2026, 12, 28, 10, 30, tzinfo=ET)
    half_close = datetime(2026, 12, 28, 13, 0, tzinfo=ET)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": entry, "close_time": half_close})
    _positions(monkeypatch, {QQQ: OPEN_SNAP})
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 10, 0, tzinfo=ET)))
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 13, 0, tzinfo=ET)))  # the close
    _session(monkeypatch, QQQ, None)
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 11, 0, tzinfo=ET)))
    _session(monkeypatch, QQQ, {"state": "expiring", "entry_time": entry})
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 11, 1, tzinfo=ET)))
    assert _rows() == []


def test_a_sampler_failure_is_logged_never_raised(db, monkeypatch, caplog):
    co = _only(monkeypatch, QQQ)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: RuntimeError("quotes down")})
    with caplog.at_level("WARNING", logger="trading.chart_overlay"):
        asyncio.run(co.sample_once(datetime(2026, 12, 28, 11, 0, tzinfo=ET)))
    assert _rows() == [] and "P&L sample failed" in caplog.text


def test_series_is_returned_in_every_state(db, monkeypatch):
    co = _only(monkeypatch, QQQ)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: OPEN_SNAP})
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 11, 0, tzinfo=ET)))
    _session(monkeypatch, QQQ, {"state": "settled", "entry_time": None})
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["state"] == "settled"
    assert item["series"] == [{"t": "2026-12-28T16:00:00Z", "total": 6.5}]


def test_samples_older_than_365_days_are_pruned_once_after_the_close(db, monkeypatch):
    co = _only(monkeypatch, QQQ)
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: OPEN_SNAP})
    old = datetime(2025, 12, 1, 11, 0, tzinfo=ET)
    asyncio.run(co.sample_once(old))
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 11, 0, tzinfo=ET)))
    assert len(_rows()) == 2                              # before the close: no prune
    _session(monkeypatch, QQQ, None)
    asyncio.run(co.sample_once(datetime(2026, 12, 28, 16, 5, tzinfo=ET)))
    rows = _rows()
    assert len(rows) == 1 and rows[0].session_date.isoformat() == "2026-12-28"


# --- never-500 hook paths and the sampler loop (CODE REVIEWER M13, M19, M20) ---

def test_a_failing_chart_session_shows_no_position(monkeypatch):
    async def boom(today):
        raise RuntimeError("store down")
    monkeypatch.setattr(get_strategy(QQQ), "chart_session", boom)
    calls = _positions(monkeypatch, {})
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["state"] == "no_position" and item["pnl"] is None and calls == []


def test_failing_lines_and_series_degrade_to_empty(monkeypatch):
    _session(monkeypatch, QQQ, {"state": "open", "entry_time": None})
    _positions(monkeypatch, {QQQ: OPEN_SNAP})

    async def boom(*a):
        raise RuntimeError("hook down")
    monkeypatch.setattr(get_strategy(QQQ), "chart_overlay", boom)
    from app.services import chart_overlay
    monkeypatch.setattr(chart, "_series_rows", boom)
    item = asyncio.run(chart.overlay("QQQ"))["strategies"][0]
    assert item["lines"] == [] and item["series"] == []
    assert item["pnl"]["total"] == 6.5


def test_the_sampler_loop_survives_a_failed_pass(monkeypatch):
    from app.services import chart_overlay as co
    passes = []

    async def sample_once():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("bad pass")

    async def sleep(seconds):
        if len(passes) >= 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(co, "sample_once", sample_once)
    monkeypatch.setattr(co.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(co.run_pnl_sampler())
    assert len(passes) == 2                        # the failed pass didn't end the task
