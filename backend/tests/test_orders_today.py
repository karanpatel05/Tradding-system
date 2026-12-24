"""GET /api/orders/today: today's app orders for the Positions page (read-only)."""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.routers import dashboard

TODAY = date(2026, 12, 24)


def _mleg(n, intent, **kw):
    return {"order_class": "mleg", "type": "limit",
            "legs": [{"position_intent": intent} for _ in range(n)], **kw}


@pytest.fixture
def orders(monkeypatch):
    rows = [
        _mleg(4, "sell_to_open", id="a", client_order_id="tsys-xsp_iron_fly-1",
              submitted_at="2026-12-24T14:45:20.1Z", qty="2", filled_qty="2",
              filled_avg_price="2.62", limit_price="2.73", status="filled"),
        {"id": "b", "client_order_id": "tsys-xsp_iron_fly-2", "type": "stop_limit",
         "submitted_at": "2026-12-24T14:46:00Z", "qty": "2", "stop_price": "1.64",
         "limit_price": "2.04", "status": "new", "side": "buy"},
        _mleg(2, "sell_to_open", id="c", client_order_id="tsys-qqq_credit_spread-9",
              submitted_at="2026-12-24T15:31:00Z", qty="1", limit_price="0.40",
              status="new"),
        _mleg(2, "buy_to_close", id="d", client_order_id="tsys-qqq_credit_spread-8",
              submitted_at="2026-12-23T20:50:00Z", qty="1", status="filled",
              filled_avg_price="0.10"),                       # yesterday: excluded
        _mleg(4, "buy_to_close", id="e", client_order_id="tsys-xsp_iron_fly-3",
              submitted_at="2026-12-25T02:00:00Z", qty="2", status="filled",
              filled_avg_price="0.05"),     # 21:00 ET on 12-24: still today in New York
    ]

    async def app_orders(status="all", **kw):
        return rows
    from app.broker import ledger
    monkeypatch.setattr(ledger, "app_orders", app_orders)
    from app.services import strategy_summary
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: TODAY)
    monkeypatch.setattr(dashboard, "alpaca_ready_cached", lambda: True)
    return rows


def get():
    from app.main import app
    return TestClient(app).get("/api/orders/today")


def test_today_only_by_new_york_date(orders):
    body = get().json()
    assert body["date"] == "2026-12-24"
    assert [o["label"] for o in body["orders"]] == [
        "iron fly open", "stop", "spread open", "iron fly close"]


def test_each_row(orders):
    rows = {o["label"]: o for o in get().json()["orders"]}
    fly = rows["iron fly open"]
    assert fly["strategy_key"] == "xsp_iron_fly" and fly["qty"] == 2
    assert fly["price"] == 2.62 and fly["price_kind"] == "fill" and fly["status"] == "filled"
    assert rows["stop"]["price"] == 2.04 and rows["stop"]["price_kind"] == "limit"
    spread = rows["spread open"]
    assert spread["strategy_key"] == "qqq_credit_spread" and spread["price"] == 0.40
    assert spread["filled_qty"] == 0


def test_503_when_alpaca_is_not_connected(orders, monkeypatch):
    monkeypatch.setattr(dashboard, "alpaca_ready_cached", lambda: False)
    assert get().status_code == 503


def test_503_when_the_read_fails(orders, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("x")
    from app.broker import ledger
    monkeypatch.setattr(ledger, "app_orders", boom)
    assert get().status_code == 503


@pytest.mark.parametrize("order,label", [
    ({"type": "stop"}, "stop"),
    ({"side": "sell", "position_intent": "sell_to_close"}, "sell close"),
    ({"order_class": "mleg", "legs": [{}] * 3}, "3-leg order"),
])
def test_labels(order, label):
    assert dashboard.order_label(order) == label


@pytest.mark.asyncio
async def test_a_monitor_read_never_writes_the_ledger_history_cache(monkeypatch):
    """The monitor token reads the cache the app keeps fresh, and never pages into it;
    before the first load it reads once and stores nothing."""
    from app.auth import session as auth
    from app.broker import ledger
    calls = []
    order = {"id": "x1", "client_order_id": "tsys-xsp_iron_fly-1", "status": "filled",
             "submitted_at": "2026-12-24T14:45:00Z", "legs": []}

    async def page(status, **kw):
        calls.append(kw.get("after"))
        return [dict(order)], order["submitted_at"], 1
    monkeypatch.setattr(ledger, "_page_orders", page)
    ledger.reset_history_cache()
    token = auth.monitor_request.set(True)
    try:
        rows = await ledger.app_orders("all")                 # not loaded: one read
        assert [r["id"] for r in rows] == ["x1"] and calls == [None]
        assert not ledger._history.loaded and ledger._history.orders == {}
    finally:
        auth.monitor_request.reset(token)
    await ledger.app_orders("all")                            # the app's own read loads it
    assert ledger._history.loaded and calls == [None, None]
    token = auth.monitor_request.set(True)
    try:
        before = dict(ledger._history.orders)
        rows = await ledger.app_orders("all")                 # loaded: no page at all
        assert [r["id"] for r in rows] == ["x1"] and len(calls) == 2
        assert ledger._history.orders == before
    finally:
        auth.monitor_request.reset(token)
    ledger.reset_history_cache()
