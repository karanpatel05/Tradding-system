"""The shadow trade_updates listener (ADR-0014 step 2): paper-locked, trader-only, keeps
only the app's events with a never-regressing snapshot, logs mleg completeness, treats a
refusal or close as "down" (backoff, one alert), and drives nothing."""
import asyncio
import json
import logging

import pytest

from app.broker import alpaca_client as ac
from app.broker import latency, trade_stream as ts
from app.config import get_settings

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(s, "enable_live_orders", True)
    monkeypatch.setattr(s, "trade_stream_shadow", True)

    async def nothing_held():          # never read the real ledger / Alpaca in tests
        return set()
    monkeypatch.setattr(ts, "_ledger_held", nothing_held)
    latency.reset()
    yield
    latency.reset()


def _frame(stream, data, binary=True):
    raw = json.dumps({"stream": stream, "data": data})
    return raw.encode() if binary else raw


AUTH_OK = _frame("authorization", {"action": "authenticate", "status": "authorized"})
LISTEN_OK = _frame("listening", {"streams": ["trade_updates"]})


def _event(event, oid, coid, status, filled="0", **order):
    return _frame("trade_updates", {"event": event, "timestamp": "2026-12-09T14:45:00.100Z",
                                    "order": {"id": oid, "client_order_id": coid,
                                              "status": status, "filled_qty": filled,
                                              "symbol": "QQQ", **order}})


class FakeWS:
    def __init__(self, handshake, events=(), close_with=None):
        self.handshake = list(handshake)
        self.events = list(events)
        self.close_with = close_with
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def recv(self):
        return self.handshake.pop(0)

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for e in self.events:
            yield e
        if self.close_with is not None:
            raise self.close_with


class Stop(BaseException):
    pass


def _connects(*sockets):
    calls = []

    def connect(url, **kw):
        calls.append((url, kw))
        if not sockets[len(calls) - 1:]:
            raise Stop
        return sockets[len(calls) - 1]
    return connect, calls


def _run(stream):
    with pytest.raises(Stop):
        asyncio.run(stream.run())


def test_url_is_paper_locked_and_observers_never_connect(monkeypatch):
    assert ts.stream_url() == "wss://paper-api.alpaca.markets/stream"
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    with pytest.raises(ac.PaperLockError):
        ts.stream_url()
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://paper-api.alpaca.markets")
    from app.engine import trader_lock
    monkeypatch.setattr(trader_lock, "is_observer", lambda: True)
    with pytest.raises(ac.TraderLockError):
        ts.stream_url()


def test_a_non_paper_base_refuses_without_connecting(monkeypatch):
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    connect, calls = _connects()
    asyncio.run(ts.TradeStream(connect).run())          # returns: refused
    assert calls == []


def test_handshake_then_only_the_apps_events_are_kept_and_logged(caplog):
    ws = FakeWS([AUTH_OK, LISTEN_OK], [
        _event("new", "o1", "tsys-qqq_credit_spread-QQQ-1", "new"),
        _event("fill", "o2", "someone-else", "filled", "5"),               # shared account
        _event("fill", "o1", "tsys-qqq_credit_spread-QQQ-1", "filled", "1",
               account_id="SECRET-ACCT"),
        _event("fill", "o3", "x-broker", "filled", "52", origin="broker"),  # #52 liquidation
        _event("fill", "o4", "y-broker", "filled", "9", origin="broker",
               symbol="AAPL"),                                # another tool's liquidation
        b"\xff not json",
    ], close_with=ConnectionError("bye"))
    connect, calls = _connects(ws)
    stream = ts.TradeStream(connect, sleep=lambda s: asyncio.sleep(0))
    with caplog.at_level(logging.DEBUG, logger="trading.broker.trade_stream"):
        _run(stream)
    assert calls[0][0] == "wss://paper-api.alpaca.markets/stream"
    assert ws.sent == [{"action": "auth", "key": "PK", "secret": "sk"},
                       {"action": "listen", "data": {"streams": ["trade_updates"]}}]
    assert set(stream.snapshots) == {"o1", "o3"} and stream.dropped == 2
    assert any(r.getMessage().startswith("TRADE_STREAM_DROPPED") and "AAPL" in r.getMessage()
               for r in caplog.records)                     # the unheld liquidation shows
    assert stream.snapshot("o1")["status"] == "filled"
    recs = [r for r in caplog.records if r.getMessage().startswith("TRADE_STREAM ")]
    lines = [r.getMessage() for r in recs]
    assert len(lines) == 3
    assert [r.levelno for r in recs] == [logging.DEBUG, logging.INFO, logging.INFO]  # "new" is routine
    assert not any("SECRET-ACCT" in l or "someone-else" in l for l in lines)
    assert all("event_to_recv_ms" in json.loads(l.split(" ", 1)[1]) for l in lines)


def test_duplicates_and_late_events_never_move_an_order_backwards():
    s = ts.TradeStream(lambda *a, **k: None)
    coid = "tsys-x-1"
    s.on_frame(_event("fill", "o1", coid, "filled", "2"))
    s.on_frame(_event("partial_fill", "o1", coid, "partially_filled", "1"))   # late
    assert s.snapshot("o1")["status"] == "filled" and s.snapshot("o1")["filled_qty"] == "2"
    s.on_frame(_event("new", "o1", coid, "new"))                              # later still
    assert s.snapshot("o1")["status"] == "filled" and s.snapshot("o1")["filled_qty"] == "2"
    s.on_frame(_event("fill", "o1", coid, "filled", "2"))                     # duplicate
    assert s.snapshot("o1")["status"] == "filled" and s.snapshot("o1")["filled_qty"] == "2"
    s.on_frame(_event("partial_fill", "o2", coid, "partially_filled", "1"))
    s.on_frame(_event("partial_fill", "o2", coid, "partially_filled", "3"))
    assert s.snapshot("o2")["filled_qty"] == "3"


def test_mleg_payload_completeness_is_checked():
    legs = [{"symbol": "QQQ261209P00500000", "side": "sell", "ratio_qty": "1", "filled_qty": "2"},
            {"symbol": "QQQ261209P00499000", "side": "buy", "ratio_qty": "1", "filled_qty": "2"}]
    assert ts.mleg_check({"order_class": "mleg", "filled_qty": "2", "legs": legs}) == {
        "complete": True, "missing": [], "legs": 2, "fills_consistent": True}
    bad = [dict(legs[0]), {k: v for k, v in legs[1].items() if k != "filled_qty"}]
    out = ts.mleg_check({"order_class": "mleg", "filled_qty": "2", "legs": bad})
    assert out["complete"] is False and out["missing"] == ["filled_qty"]
    assert ts.mleg_check({"order_class": "mleg", "filled_qty": "2"}) == {
        "complete": False, "missing": ["legs"]}
    assert ts.mleg_check({"order_class": "simple"}) is None


def test_a_refusal_is_down_with_its_text_backoff_and_one_alert(monkeypatch):
    """A connection-limit style refusal is logged verbatim; reconnect backs off 1, 2, 4
    ... capped at 30 s; one alert once the outage passes 5 minutes."""
    refused = _frame("listening", {"error": "connection limit exceeded", "code": 406})
    sockets = [FakeWS([AUTH_OK, refused]) for _ in range(8)]
    connect, calls = _connects(*sockets)
    clock = {"t": 1000.0}
    sleeps, alerts = [], []

    async def sleep(s):
        sleeps.append(s)
        clock["t"] += s + 60          # a minute passes per attempt

    async def alert(msg):
        alerts.append(msg)
    monkeypatch.setattr(ts, "_alert", alert)
    stream = ts.TradeStream(connect, wall=lambda: clock["t"], sleep=sleep)
    _run(stream)
    assert "connection limit exceeded" in stream.last_error
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]
    assert len(alerts) == 1 and "trading is unaffected" in alerts[0]
    assert stream.connected is False and stream.down_since is not None


def test_routing_off_or_shadow_off_never_connects(monkeypatch):
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    connect, calls = _connects()
    naps = []

    async def sleep(s):
        naps.append(s)
        if len(naps) == 2:
            raise Stop
    with pytest.raises(Stop):
        asyncio.run(ts.TradeStream(connect, sleep=sleep).run())
    assert calls == [] and naps == [ts.IDLE_CHECK_SECONDS] * 2
    monkeypatch.setattr(get_settings(), "enable_live_orders", True)
    monkeypatch.setattr(get_settings(), "trade_stream_shadow", False)
    naps.clear()
    with pytest.raises(Stop):
        asyncio.run(ts.TradeStream(connect, sleep=sleep).run())
    assert calls == []


def test_cancel_stops_it_cleanly():
    class Hang(FakeWS):
        async def _iter(self):
            await asyncio.sleep(3600)
            yield b""
    ws = Hang([AUTH_OK, LISTEN_OK])
    stream = ts.TradeStream(lambda *a, **k: ws)

    async def go():
        task = asyncio.create_task(stream.run())
        await asyncio.sleep(0.01)
        assert stream.connected
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    assert stream.connected is False


def test_latency_records_when_the_stream_saw_the_final_status(monkeypatch):
    """GET /api/orders/latency compares the stream's final event with the REST read."""
    walls = iter([100.0, 101.5])          # intent, REST observed (the stream has its own clock)
    monkeypatch.setattr(latency, "_wall", lambda: next(walls))
    latency.on_intent("qqq_credit_spread-QQQ-1", "qqq_credit_spread", "QQQ", "enter", 1)
    coid = ac.tag("qqq_credit_spread-QQQ-1")
    s = ts.TradeStream(lambda *a, **k: None, wall=lambda: 100.2)
    s.on_frame(_event("fill", "o1", coid, "filled", "1", filled_at="2026-12-09T14:45:00Z"))
    latency.on_order_read({"id": "o1", "client_order_id": coid, "status": "filled",
                           "filled_qty": "1", "filled_at": "2026-12-09T14:45:00Z"}, 50.0)
    v = latency.snapshot()["orders"][0]
    assert v["stream_events"] == 1 and v["stream_final_at_local"] is not None
    assert v["stream_lead_ms"] == pytest.approx(1300.0)       # REST saw it 1.3 s later


def test_the_endpoint_reports_the_stream_status():
    from fastapi.testclient import TestClient

    from app.main import app
    body = TestClient(app).get("/api/orders/latency").json()
    assert body["stream"] in ({"connected": False, "started": False},) or "connected" in body["stream"]


def test_final_orders_are_pruned_after_an_hour(monkeypatch):
    monkeypatch.setattr(ts, "PRUNE_ABOVE", 2)
    clock = {"t": 0.0}
    s = ts.TradeStream(lambda *a, **k: None, wall=lambda: clock["t"])
    s.on_frame(_event("fill", "old", "tsys-x-1", "filled", "1"))
    s.on_frame(_event("new", "working", "tsys-x-2", "new"))
    clock["t"] = 4000.0
    s.on_frame(_event("fill", "fresh", "tsys-x-3", "filled", "1"))
    assert set(s.snapshots) == {"working", "fresh"}          # an old final order goes


def test_it_is_off_by_default():
    """Nothing connects at deploy until SYSTEM MAINTAINENCE turns it on (after the probe)."""
    from app.config import Settings
    assert Settings.model_fields["trade_stream_shadow"].default is False


LIQ = dict(origin="broker", symbol="QQQ261209P00652000", order_class="simple", side="buy")


def test_a_liquidation_of_a_position_held_before_the_restart_is_kept(caplog):
    """12-09: the QQQ spread was entered at 10:30, the listener started at 13:33, and
    Alpaca's 15:45 liquidation was filtered. The held set now comes from the ledger."""
    calls = []

    async def held():
        calls.append(1)
        return {"QQQ261209P00652000", "QQQ261209P00651000"}
    ws = FakeWS([AUTH_OK, LISTEN_OK],
                [_event("fill", "liq", "broker-xyz", "filled", "55", **LIQ)],
                close_with=ConnectionError("bye"))
    connect, _ = _connects(ws)
    stream = ts.TradeStream(connect, sleep=lambda s: asyncio.sleep(0), held=held)
    with caplog.at_level(logging.INFO, logger="trading.broker.trade_stream"):
        _run(stream)
    assert calls == [1]                                      # seeded at connect
    assert "liq" in stream.snapshots and stream.dropped == 0
    assert stream.status()["held"] == 2


def test_a_broker_event_on_an_unheld_contract_is_dropped_but_logged(caplog):
    s = ts.TradeStream(lambda *a, **k: None)
    with caplog.at_level(logging.INFO, logger="trading.broker.trade_stream"):
        s.on_frame(_event("fill", "x1", "broker-1", "filled", "9", **{**LIQ, "symbol": "AAPL"}))
        s.on_frame(_event("fill", "x2", "other-tool-7", "filled", "3", symbol="QQQ"))
    assert s.dropped == 2 and not s.snapshots
    msgs = [r.getMessage() for r in caplog.records]
    dropped = [m for m in msgs if m.startswith("TRADE_STREAM_DROPPED")]
    assert len(dropped) == 1 and '"symbols":["AAPL"]' in dropped[0]
    assert not any("other-tool-7" in m for m in msgs)      # other tools' orders unlogged


def test_held_is_refreshed_on_every_reconnect_and_a_failed_read_keeps_the_last_set():
    reads = iter([{"A1"}, RuntimeError("ledger unreadable"), {"B2"}])

    async def held():
        v = next(reads)
        if isinstance(v, Exception):
            raise v
        return v
    sockets = [FakeWS([AUTH_OK, LISTEN_OK], close_with=ConnectionError("x")) for _ in range(3)]
    connect, calls = _connects(*sockets)
    seen = []
    stream = ts.TradeStream(connect, held=held)

    async def sleep(_):
        seen.append(set(stream.held))
    stream._sleep = sleep
    _run(stream)
    assert seen == [{"A1"}, {"A1"}, {"B2"}]                  # failed read kept {"A1"}


def test_held_is_refreshed_every_minute_while_connected(monkeypatch):
    monkeypatch.setattr(ts, "HELD_REFRESH_SECONDS", 0.01)
    n = {"reads": 0}

    async def held():
        n["reads"] += 1
        return {f"S{n['reads']}"}

    class Hang(FakeWS):
        async def _iter(self):
            await asyncio.sleep(0.2)
            raise ConnectionError("done")
            yield b""
    connect, _ = _connects(Hang([AUTH_OK, LISTEN_OK]))
    stream = ts.TradeStream(connect, sleep=lambda s: asyncio.sleep(0), held=held)
    _run(stream)
    assert n["reads"] >= 3                                   # connect + periodic refreshes


def test_no_refresher_task_outlives_its_connection(monkeypatch):
    """CODE REVIEWER N1: each reconnect must stop the previous minute-refresher, or
    reconnects leak ledger-reading tasks."""
    monkeypatch.setattr(ts, "HELD_REFRESH_SECONDS", 0.005)
    left = {}

    async def held():
        return set()

    class Short(FakeWS):
        async def _iter(self):
            await asyncio.sleep(0.03)
            raise ConnectionError("drop")
            yield b""
    connect, _ = _connects(*[Short([AUTH_OK, LISTEN_OK]) for _ in range(3)])

    async def go():
        stream = ts.TradeStream(connect, sleep=lambda s: asyncio.sleep(0), held=held)
        with pytest.raises(Stop):
            await stream.run()
        left["n"] = sum(1 for t in asyncio.all_tasks()
                        if t.get_coro().__qualname__.endswith("_refresh_held_loop") and not t.done())
    asyncio.run(go())
    assert left["n"] == 0


def test_a_shutdown_cancel_during_the_refresher_teardown_still_ends_the_task(monkeypatch):
    """CODE REVIEWER F1: the connection closes while a refresh is in flight, and the
    lifespan's cancel arrives while the finally waits for the refresher to stop. The
    task must end (CancelledError), never swallow the cancel and reconnect (which would
    hang shutdown and keep the trader lock)."""
    monkeypatch.setattr(ts, "HELD_REFRESH_SECONDS", 0.001)
    reads = {"n": 0}

    async def held():
        reads["n"] += 1
        if reads["n"] == 1:
            return set()                      # the connect seed: instant
        try:
            await asyncio.sleep(10)           # a refresh in flight
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)         # slow teardown (e.g. httpx cleanup)
            raise
        return set()

    class Close(FakeWS):
        async def _iter(self):
            await asyncio.sleep(0.02)         # the refresher is mid-read by now
            raise ConnectionError("closed by Alpaca")
            yield b""
    sockets = [Close([AUTH_OK, LISTEN_OK]) for _ in range(5)]
    connect, calls = _connects(*sockets)

    async def go():
        stream = ts.TradeStream(connect, sleep=lambda s: asyncio.sleep(0), held=held)
        task = asyncio.create_task(stream.run())
        await asyncio.sleep(0.04)             # inside the finally's 50 ms teardown window
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done and task.cancelled()
        return len(calls)
    assert asyncio.run(go()) == 1             # never reconnected after the cancel
