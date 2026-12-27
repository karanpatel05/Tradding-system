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

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")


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


async def _run_order(monkeypatch, handler):
    _mock(monkeypatch, handler)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    from app.broker import alpaca_client as ac
    if out.get("order_id"):
        await ac.request("GET", f"/v2/orders/{out['order_id']}")
    return out


@pytest.mark.asyncio
async def test_a_broken_recorder_never_changes_an_order(monkeypatch):
    """Measurement must not affect trading: with every recorder internal raising, the
    order, its readback and the result are identical to a healthy run."""
    await init_db()
    healthy = ReadBroker()
    healthy.state["alp-1"] = {"id": "alp-1", "status": "filled"}
    good = await _run_order(monkeypatch, healthy)

    latency.reset()
    broken = ReadBroker()
    broken.state["alp-1"] = {"id": "alp-1", "status": "filled"}

    def boom(*a, **k):
        raise RuntimeError("recorder broken")
    for name in ("view", "_template", "_iso", "_ref_of", "_depth_short"):
        monkeypatch.setattr(latency, name, boom)
    monkeypatch.setattr(latency.logger, "info", boom)

    class Broken(dict):
        def __setitem__(self, *a):
            raise RuntimeError("boom")

        def get(self, *a, **k):
            raise RuntimeError("boom")
    monkeypatch.setattr(latency, "_records", Broken())
    monkeypatch.setattr(latency, "_http", Broken())
    bad = await _run_order(monkeypatch, broken)
    assert {k: v for k, v in bad.items() if k != "ref"} == \
        {k: v for k, v in good.items() if k != "ref"}            # the ref is a fresh uuid
    assert bad["ref"].startswith("-QQQ-")
    assert len(broken.posts) == len(healthy.posts) == 1
    assert [r.method for r in broken.requests] == [r.method for r in healthy.requests]


@pytest.mark.asyncio
async def test_a_transport_error_is_still_raised_and_classified_the_same(monkeypatch):
    await init_db()

    def timeout(req):
        if req.method == "POST":
            raise httpx.ConnectTimeout("no route", request=req)
        return ReadBroker()(req)
    _mock(monkeypatch, timeout)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    assert out["transmitted"] is False and out["unknown_state"] is True
    assert "ConnectTimeout" in out["detail"]
    rec = latency.snapshot()["orders"][0]
    assert rec["status"] == "unknown"
    assert latency.snapshot()["http"]["POST /v2/orders"]["errors"] == {"transport_error": 1}
    from app.broker import alpaca_client as ac
    with pytest.raises(httpx.ConnectTimeout):
        await ac.request("POST", "/v2/orders", json={})


@pytest.mark.asyncio
async def test_post_ms_is_the_post_round_trip_only(monkeypatch):
    """The perm-id DB write after the POST is not counted as Alpaca's time."""
    await init_db()
    _mock(monkeypatch, ReadBroker())
    import asyncio
    from app.engine import order_store
    real = order_store.mark_perm_id

    async def slow_mark(*a, **k):
        await asyncio.sleep(0.2)
        return await real(*a, **k)
    monkeypatch.setattr(order_store, "mark_perm_id", slow_mark)
    await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    rec = latency.snapshot()["orders"][0]
    assert rec["post_ms"] is not None and rec["post_ms"] < 150


@pytest.mark.asyncio
async def test_an_observer_refusal_is_not_sent(monkeypatch):
    await init_db()
    broker = ReadBroker()
    _mock(monkeypatch, broker)
    monkeypatch.setattr(ord_mod, "_observer_blocked", lambda: None)
    real_transmit = ord_mod._transmit_order

    async def refused(body, ref, what):
        return {"transmitted": False, "detail": "observer", "ref": ref}
    monkeypatch.setattr(ord_mod, "_transmit_order", refused)
    await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    rec = latency.snapshot()["orders"][0]
    assert rec["status"] == "not_sent" and rec["post_ms"] is None
    assert broker.posts == []


@pytest.mark.asyncio
async def test_decided_and_order_context_are_recorded(monkeypatch):
    await init_db()
    _mock(monkeypatch, ReadBroker())
    legs = [{"symbol": "QQQ260807C00725000", "side": "sell", "bid": 1.0, "ask": 1.1,
             "bid_size": 1, "ask_size": 40},
            {"symbol": "QQQ260904C00725000", "side": "buy", "bid": 0.5, "ask": 0.6,
             "bid_size": 30, "ask_size": 30}]
    with latency.decided("xsp_entry/2026-12-09"), \
            latency.order_context(limit=1.0, mid_at_send=1.02, natural_at_send=0.9,
                                  attempt=3, legs=legs, secret="never-kept"):
        await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, quantity=5)
    rec = latency.snapshot()["orders"][0]
    assert rec["action_id"] == "xsp_entry/2026-12-09"
    assert rec["decision_to_request_ms"] is not None and rec["decision_to_request_ms"] >= 0
    assert rec["context"]["mid_at_send"] == 1.02 and rec["context"]["attempt"] == 3
    assert "secret" not in rec["context"]
    assert rec["depth_short"] == ["QQQ260807C00725000"]       # sold leg: bid size 1 < 5


def test_annotate_adds_context_later():
    latency.on_intent("r1", "s", "XSP", "x", 2)
    latency.annotate("r1", limit=3.2, bogus=1)
    rec = latency.snapshot()["orders"][0]
    assert rec["context"] == {"limit": 3.2}


def test_http_errors_and_429s_are_counted_per_template():
    latency.on_http("GET", "/v2/orders/0123456789abcdef0123", 5.0, 429)
    latency.on_http("GET", "/v2/orders/0123456789abcdef0124", 5.0, 404)
    latency.on_http("GET", "/v2/orders/0123456789abcdef0125", 5.0, 200)
    latency.on_http("GET", "/v2/orders/0123456789abcdef0126", 5.0, 503)
    assert latency.snapshot()["http"]["GET /v2/orders/{id}"]["errors"] == {
        "429": 1, "4xx": 1, "5xx": 1}


def test_a_replaced_order_is_final_and_a_late_ack_never_unfinishes_it():
    latency.on_intent("r1", "s", "QQQ", "spread_close", 1)
    latency.on_submit_start("r1", "close")
    latency.on_order_read({"id": "o1", "client_order_id": latency._records["r1"]["_coid"],
                           "status": "replaced"}, 3.0)
    latency.on_submit_done("r1", {"transmitted": True, "order_id": "o1"})
    rec = latency.snapshot()["orders"][0]
    assert rec["status"] == "replaced" and rec["observed_at_local"] is not None


def test_http_paths_are_grouped_by_template():
    latency.on_http("GET", "/v2/orders/4604fa14-1706-4006-9c18-5f0e2e57eadd", 12.0, 200)
    latency.on_http("get", "/v2/orders/0123456789abcdef0123", 20.0, 200)
    latency.on_http("DELETE", "/v2/orders/0123456789abcdef0123", 5.0, 204)
    http = latency.snapshot()["http"]
    assert http["GET /v2/orders/{id}"]["n"] == 2 and http["GET /v2/orders/{id}"]["max"] == 20.0
    assert http["DELETE /v2/orders/{id}"]["n"] == 1


def test_only_the_last_orders_are_kept_finished_ones_first():
    latency.on_intent("resting-stop", "xsp_iron_fly", "XSP", "stop", 1)   # never finishes
    for i in range(latency.MAX_ORDERS + 25):
        latency.on_intent(f"r{i}", "s", "QQQ", "x", 1)
        if i < 30:
            latency._records[f"r{i}"]["logged_final"] = True
    snap = latency.snapshot(limit=latency.MAX_ORDERS)
    refs = {o["ref"] for o in snap["orders"]}
    assert len(snap["orders"]) == latency.MAX_ORDERS
    assert "resting-stop" in refs                      # the open stop survived
    assert "r0" not in refs and "r30" in refs           # finished ones went first


def test_the_endpoint_is_read_only_and_serves_the_snapshot():
    from fastapi.testclient import TestClient

    from app.main import app
    latency.on_intent("r1", "xsp_iron_fly", "XSP", "combo_buy", 2)
    client = TestClient(app)
    body = client.get("/api/orders/latency?limit=5").json()
    assert body["orders"][0]["ref"] == "r1" and "summary" in body and "http" in body
    assert client.post("/api/orders/latency").status_code == 405     # GET only



@pytest.mark.asyncio
async def test_read_counts_are_per_order_and_stop_after_final(monkeypatch):
    """A finished order keeps appearing in every ledger history page; its counters must
    not keep growing, and a listing's time is never charged to an order."""
    await init_db()
    broker = ReadBroker()
    _mock(monkeypatch, broker)
    from app.broker import alpaca_client as ac
    from app.broker.ledger import app_orders
    a = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    b = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0)
    coid_a, coid_b = broker.posts[0]["client_order_id"], broker.posts[1]["client_order_id"]
    broker.orders[:] = [{"id": a["order_id"], "client_order_id": coid_a, "status": "new"},
                        {"id": b["order_id"], "client_order_id": coid_b, "status": "new"}]
    await app_orders("all")                                   # one listing page: both
    broker.state[a["order_id"]] = {"id": a["order_id"], "status": "filled",
                                   "filled_at": "2026-12-08T15:00:00Z"}
    await ac.request("GET", f"/v2/orders/{a['order_id']}")    # A finishes
    broker.orders[0]["status"] = "filled"
    for _ in range(5):                                        # later ledger reads
        await app_orders("all")
    await ac.request("GET", f"/v2/orders/{a['order_id']}")
    recs = {r["order_id"]: r for r in latency.snapshot()["orders"]}
    ra, rb = recs[a["order_id"]], recs[b["order_id"]]
    assert (ra["reads"], ra["list_reads"]) == (1, 1)          # frozen at final
    assert (rb["reads"], rb["list_reads"]) == (0, 6)          # B still open: counted
    assert rb["read_ms_total"] == 0.0                         # listings never charged
    assert ra["read_ms_total"] > 0
