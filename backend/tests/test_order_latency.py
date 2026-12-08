"""ADR-0010 task 1: per-order latency stages and Alpaca HTTP timings are measured and
logged, and measuring never changes what an order does. HTTP through MockTransport."""
import json
import logging

import httpx
import pytest

from app.broker import latency
from app.broker import orders as ord_mod
from app.config import get_settings
from app.db.base import init_db
from tests.test_orders_alpaca import LEG_A, LEG_B, Broker, _mock


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(s, "enable_live_orders", True)
    latency.reset()
    yield
    latency.reset()


class ReadBroker(Broker):
    """Broker plus GET /v2/orders/{id}, serving whatever ``state`` says for that id."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.state: dict[str, dict] = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and path.startswith("/v2/orders/") and ":" not in path:
            oid = path.rsplit("/", 1)[-1]
            o = self.state.get(oid)
            return httpx.Response(200, json=o) if o else httpx.Response(404, json={"message": "nf"})
        return super().__call__(req)


def _legs():
    return [{**LEG_A, "action": "SELL"}, {**LEG_B, "action": "BUY"}]


def _latency_lines(caplog):
    return [json.loads(r.getMessage().split("ORDER_LATENCY ", 1)[1])
            for r in caplog.records if "ORDER_LATENCY" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_filled_combo_records_every_stage_and_logs_twice(monkeypatch, caplog):
    await init_db()
    broker = ReadBroker()
    _mock(monkeypatch, broker)
    clock = iter([1000.0 + i * 0.05 for i in range(200)])
    monkeypatch.setattr(latency, "_wall", lambda: next(clock))
    from app.broker import alpaca_client as ac
    with caplog.at_level(logging.INFO, logger="trading.latency"):
        out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, strategy_key="qqq_x")
        assert out["transmitted"] is True
        oid = out["order_id"]
        broker.state[oid] = {"id": oid, "status": "new", "submitted_at": "1970-01-01T00:16:40.12Z"}
        await ac.request("GET", f"/v2/orders/{oid}")
        broker.state[oid] = {"id": oid, "status": "filled", "filled_qty": "1",
                             "submitted_at": "1970-01-01T00:16:40.12Z",
                             "filled_at": "1970-01-01T00:16:40.17Z"}
        await ac.request("GET", f"/v2/orders/{oid}")
        await ac.request("GET", f"/v2/orders/{oid}")       # a later read: no second final
    lines = _latency_lines(caplog)
    assert [l["event"] for l in lines] == ["submit", "final"]
    final = lines[-1]
    assert final["order_id"] == oid and final["status"] == "filled"
    assert final["strategy"] == "qqq_x" and final["intent"].startswith("combo_")
    assert final["reads"] == 2 and final["broker_fill_ms"] == 50.0
    # local clock: requested 1000.00, POST start 1000.10, final read 1000.20
    assert final["request_to_submit_ms"] == 100.0 and final["request_to_observed_ms"] == 200.0
    assert final["submit_to_broker_ms"] == 20.0 and final["fill_to_observed_ms"] == 30.0
    for field in ("request_to_submit_ms", "post_ms", "request_to_observed_ms",
                  "submit_to_broker_ms", "fill_to_observed_ms"):
        assert final[field] is not None, field
    assert final["request_to_submit_ms"] > 0          # the ledger read before the POST counts

    snap = latency.snapshot()
    assert snap["orders"][0]["order_id"] == oid
    assert snap["summary"][f"qqq_x {final['intent']}"]["broker_fill_ms"]["n"] == 1
    assert "POST /v2/orders" in snap["http"] and "GET /v2/orders" in snap["http"]


@pytest.mark.asyncio
async def test_a_listing_read_also_observes_the_fill(monkeypatch):
    await init_db()
    broker = ReadBroker()
    _mock(monkeypatch, broker)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    coid = broker.posts[-1]["client_order_id"]
    broker.orders.append({"id": "someone-else", "client_order_id": "manual-1", "status": "filled"})
    broker.orders.append({"id": out["order_id"], "client_order_id": coid, "status": "filled",
                          "submitted_at": "2026-12-08T15:00:00Z",
                          "filled_at": "2026-12-08T15:00:00.25Z"})
    from app.broker.ledger import app_orders
    await app_orders("all")
    rec = latency.snapshot()["orders"][0]
    assert rec["status"] == "filled" and rec["broker_fill_ms"] == 250.0
    assert len(latency.snapshot()["orders"]) == 1      # the manual order is not tracked


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expect", [(422, "refused"), (503, "unknown")])
async def test_refused_or_unknown_posts_are_recorded_and_unchanged(monkeypatch, status, expect):
    await init_db()
    _mock(monkeypatch, ReadBroker(post_status=status, post_json={"message": "nope"}))
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    assert out["transmitted"] is False
    assert bool(out.get("unknown_state")) is (status == 503)
    rec = latency.snapshot()["orders"][0]
    assert rec["status"] == expect and rec["post_ms"] is not None and rec["order_id"] is None


@pytest.mark.asyncio
async def test_a_broken_recorder_never_changes_an_order(monkeypatch):
    """Measurement must not affect trading: even a recorder in a bad state lets the
    order through with the same result."""
    await init_db()
    broker = ReadBroker()
    _mock(monkeypatch, broker)

    class Broken(dict):
        def __setitem__(self, *a):
            raise RuntimeError("boom")

        def get(self, *a, **k):
            raise RuntimeError("boom")
    monkeypatch.setattr(latency, "_records", Broken())
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    assert out["transmitted"] is True and out["order_id"].startswith("alp-")
    assert len(broker.posts) == 1


@pytest.mark.asyncio
async def test_decided_marks_the_strategy_decision(monkeypatch):
    await init_db()
    _mock(monkeypatch, ReadBroker())
    with latency.decided("stop trigger short_put"):
        await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    rec = latency.snapshot()["orders"][0]
    assert rec["decision"] == "stop trigger short_put"
    assert rec["decision_to_request_ms"] is not None and rec["decision_to_request_ms"] >= 0


def test_http_paths_are_grouped_by_template():
    latency.on_http("GET", "/v2/orders/4604fa14-1706-4006-9c18-5f0e2e57eadd", 12.0, 200)
    latency.on_http("get", "/v2/orders/0123456789abcdef0123", 20.0, 200)
    latency.on_http("DELETE", "/v2/orders/0123456789abcdef0123", 5.0, 204)
    http = latency.snapshot()["http"]
    assert http["GET /v2/orders/{id}"]["n"] == 2 and http["GET /v2/orders/{id}"]["max"] == 20.0
    assert http["DELETE /v2/orders/{id}"]["n"] == 1


def test_only_the_last_orders_are_kept():
    for i in range(latency.MAX_ORDERS + 25):
        latency.on_intent(f"r{i}", "s", "QQQ", "x", 1)
    snap = latency.snapshot(limit=latency.MAX_ORDERS)
    assert len(snap["orders"]) == latency.MAX_ORDERS
    assert snap["orders"][-1]["ref"] == "r25"


def test_the_endpoint_is_read_only_and_serves_the_snapshot():
    from fastapi.testclient import TestClient

    from app.main import app
    latency.on_intent("r1", "xsp_iron_fly", "XSP", "combo_buy", 2)
    body = TestClient(app).get("/api/orders/latency?limit=5").json()
    assert body["orders"][0]["ref"] == "r1" and "summary" in body and "http" in body
