"""SPY shares delivered to the SPY iron fly by exercise/assignment are closed at market as
soon as the broker shows them, only when the lot is proved to be the fly's and no exit
is already working.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_spyx.db ../.venv/bin/python -m pytest tests/test_spy_delivered_share_exit.py
"""
from __future__ import annotations

import pytest

from app.broker import ledger, orders
from app.broker.ledger import SpyShareClose
from app.strategies.xsp_iron_fly import spy_settlement, store


@pytest.fixture
def world(monkeypatch):
    state = {"delivery": SpyShareClose(owned=True), "lot": {"id": 7, "qty": 100, "remaining": 100},
             "sent": [], "alerts": []}

    async def reconcile(**kw):
        return state["delivery"]

    async def lots():
        return [state["lot"]]

    async def submit(shares, *, reason=""):
        state["sent"].append(shares)
        return {"transmitted": True, "order_id": "ord1"}

    async def alert(kind, msg, data=None):
        state["alerts"].append((kind, msg))

    import app.services.alerts as alerts
    monkeypatch.setattr(ledger, "reconcile_spy_share_close", reconcile)
    monkeypatch.setattr(store, "open_spy_deliveries", lots)
    monkeypatch.setattr(orders, "submit_delivered_spy_exit", submit)
    monkeypatch.setattr(alerts, "send_alert", alert)
    spy_settlement._last_issue.clear()
    return state


@pytest.mark.asyncio
async def test_long_delivery_is_sold_at_market(world):
    out = await spy_settlement.dispose_delivered_shares()
    assert out == {"action": "submitted", "detail": None, "order_id": "ord1"}
    assert world["sent"] == [100]
    assert world["alerts"] and "market sell x100 sent" in world["alerts"][0][1]


@pytest.mark.asyncio
async def test_short_delivery_is_bought_back(world):
    world["lot"] = {"id": 8, "qty": -100, "remaining": 100}
    await spy_settlement.dispose_delivered_shares()
    assert world["sent"] == [-100]


@pytest.mark.asyncio
async def test_partially_closed_lot_sells_only_the_remainder(world):
    world["lot"] = {"id": 9, "qty": 200, "remaining": 50}
    await spy_settlement.dispose_delivered_shares()
    assert world["sent"] == [50]


@pytest.mark.asyncio
async def test_nothing_sent_while_an_exit_is_working(world):
    world["delivery"] = SpyShareClose(owned=True, working=True)
    assert (await spy_settlement.dispose_delivered_shares())["action"] == "working"
    assert world["sent"] == []


@pytest.mark.asyncio
async def test_nothing_sent_when_not_owned(world):
    world["delivery"] = SpyShareClose(owned=False)
    assert (await spy_settlement.dispose_delivered_shares())["action"] == "none"
    assert world["sent"] == []


@pytest.mark.asyncio
async def test_unproved_lot_is_held_and_alerted_once(world):
    world["delivery"] = SpyShareClose(issue="SPY ledger or account quantity differs")
    for _ in range(3):
        out = await spy_settlement.dispose_delivered_shares()
    assert out["action"] == "held" and world["sent"] == []
    assert len(world["alerts"]) == 1 and "not sold" in world["alerts"][0][1]


@pytest.mark.asyncio
async def test_booking_check_runs_after_the_sale(world, monkeypatch):
    calls = []

    async def dispose():
        calls.append("dispose")
        return {}

    async def get_session(key, d):
        calls.append("get")
        return {"status": "settled"}
    monkeypatch.setattr(spy_settlement, "dispose_delivered_shares", dispose)
    monkeypatch.setattr(store, "get_session", get_session)
    out = await spy_settlement.reconcile_delivered_shares(
        {"strategy_key": "spy_iron_fly", "session_date": "2026-11-30"})
    assert calls == ["dispose", "get"] and out == {"status": "settled"}


# --- the order helper ----------------------------------------------------------------
@pytest.fixture
def routing(monkeypatch):
    from app.config import get_settings
    st = get_settings()
    monkeypatch.setattr(st, "apca_api_key_id", "k")
    monkeypatch.setattr(st, "apca_api_secret_key", "x")
    monkeypatch.setattr(st, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(st, "enable_live_orders", True)
    seen = {"intents": [], "bodies": []}

    async def intent(key, symbol, kind, qty):
        seen["intents"].append((key, symbol, kind, qty))
        return "ref1"

    async def transmit(body, ref, what):
        seen["bodies"].append(body)
        return {"transmitted": True, "order_id": "o1", "ref": ref}
    import app.engine.order_store as order_store
    monkeypatch.setattr(order_store, "record_intent", intent)
    monkeypatch.setattr(orders, "_transmit", transmit)
    return seen


@pytest.mark.asyncio
async def test_helper_sends_a_tagged_market_order_attributed_to_the_fly(routing):
    out = await orders.submit_delivered_spy_exit(100)
    assert out["transmitted"] and out["order_id"] == "o1"
    assert routing["intents"] == [("spy_iron_fly", "SPY", "exit_long", 100)]
    (b,) = routing["bodies"]
    assert (b["symbol"], b["side"], b["type"], b["qty"], b["time_in_force"]) == (
        "SPY", "sell", "market", "100", "day")
    await orders.submit_delivered_spy_exit(-300)
    assert routing["intents"][-1] == ("spy_iron_fly", "SPY", "exit_short", 300)
    assert routing["bodies"][-1]["side"] == "buy"


@pytest.mark.asyncio
async def test_helper_never_simulates_when_routing_is_off(routing, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    out = await orders.submit_delivered_spy_exit(100)
    assert not out["transmitted"] and "ENABLE_LIVE_ORDERS" in out["detail"]
    assert "fill_price" not in out and routing["intents"] == []


@pytest.mark.asyncio
async def test_helper_respects_the_paper_lock(routing, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    out = await orders.submit_delivered_spy_exit(100)
    assert not out["transmitted"] and routing["intents"] == []
