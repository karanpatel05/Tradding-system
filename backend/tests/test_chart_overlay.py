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


def test_no_session_today_is_no_position(monkeypatch):
    _session(monkeypatch, QQQ, None)
    calls = _positions(monkeypatch, {})
    item, = asyncio.run(chart.overlay("QQQ"))["strategies"]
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
    item, = body["strategies"]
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


def test_the_default_session_mapping():
    strat = get_strategy(QQQ)

    async def mapped(status):
        async def today(day):
            return {"status": status, "reason": "", "realized_pnl": None} if status else None
        strat_session_today = strat.session_today
        try:
            object.__setattr__(strat, "session_today", today)
            from app.strategies.base import BaseStrategy
            return await BaseStrategy.chart_session(strat, AS_OF.date())
        finally:
            object.__setattr__(strat, "session_today", strat_session_today)

    assert asyncio.run(mapped(None)) is None
    assert asyncio.run(mapped("waiting")) is None
    assert asyncio.run(mapped("open"))["state"] == "open"
    assert asyncio.run(mapped("expiry_pending"))["state"] == "expiring"
    assert asyncio.run(mapped("closed"))["state"] == "settled"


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
