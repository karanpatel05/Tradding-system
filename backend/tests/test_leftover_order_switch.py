"""ADR-0029, part C: the order-routing switch is gone. For one release an
``ENABLE_LIVE_ORDERS=false`` left in the settings blocks NEW entries of the armed service
only: every close, stop, Kill and flatten is still sent."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.broker import account_mode as am
from app.broker import orders
from app.config import Settings, get_settings
from app.engine import trader_lock
from app.engine import kill_share_close as ksc
from tests.test_order_arming import alerts, live_service, quiet_startup  # noqa: F401
from tests.test_qqq_expiry import broker  # noqa: F401
from tests.test_qqq_spread_broker import L, S, routed  # noqa: F401


@pytest.fixture
def leftover(monkeypatch):
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)


# --- the setting and the old route -----------------------------------------------------------------
def test_without_the_line_nothing_is_blocked():
    assert Settings.model_fields["enable_live_orders"].default is True
    assert get_settings().enable_live_orders is True


@pytest.mark.parametrize("how", ["file", "environment"])
@pytest.mark.parametrize("value, on", [
    ("true", True), ("True", True), ("1", True), (" yes ", True), ("on", True),
    ("false", False), ("0", False), ("off", False), (" false ", False), ("", False),
    ("   ", False), ("FALSE", False), ("TRUE", True), ("flase", False), ("true false", False),
    ("2", False)])
def test_no_leftover_line_stops_the_start_and_only_a_clear_true_passes(tmp_path, monkeypatch,
                                                                       value, on, how):
    env = tmp_path / "settings.env"
    env.write_text(f"ENABLE_LIVE_ORDERS={value}\n" if how == "file" else "")
    if how == "environment":
        monkeypatch.setenv("ENABLE_LIVE_ORDERS", value)
    assert Settings(_env_file=str(env)).enable_live_orders is on


@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("body", [{"enabled": True}, {"enabled": False}, None])
def test_the_old_route_answers_410_and_changes_nothing(settings_writer, body):
    settings_writer.write_text("EXISTING=1\n")
    r = TestClient(main.app).put("/api/system/live-orders", json=body)
    assert r.status_code == 410 and "Reload this page" in r.json()["detail"]
    assert settings_writer.read_text() == "EXISTING=1\n"
    assert am.entries_block_reason() is None


# --- what it blocks --------------------------------------------------------------------------------
@pytest.mark.usefixtures("armed")
def test_the_armed_service_shows_the_block(leftover):
    out = TestClient(main.app).get("/api/system/status").json()
    assert out["live_orders_enabled"] is False
    assert "ENABLE_LIVE_ORDERS" in out["entries_blocked"]


def test_an_unarmed_process_ignores_it(leftover):
    out = TestClient(main.app).get("/api/system/status").json()
    assert out["live_orders_enabled"] is True and "entries_blocked" not in out


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_neither_a_morning_pass_nor_a_new_day_lifts_it(leftover, monkeypatch):
    async def passes(*a):
        return None
    monkeypatch.setattr(am, "startup_check", passes)
    monkeypatch.setattr(am, "revalidate_live_keys", passes)
    assert await am.morning_recheck(engine=object()) is None            # the 09:15 check passed
    assert am.entries_block_reason() == am.LEFTOVER_REASON
    monkeypatch.setattr(am, "_today_et", lambda: date(2099, 1, 2))
    assert am.entries_block_reason() == am.LEFTOVER_REASON


@pytest.mark.usefixtures("armed")
def test_a_failed_morning_check_is_still_its_own_block(monkeypatch):
    am._set_entries_block("the morning live account check failed: x")
    try:
        assert am.entries_block_reason() == "the morning live account check failed: x"
    finally:
        am._set_entries_block(None)


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_the_qqq_entry_is_skipped_and_its_worker_keeps_running(leftover):
    from app.strategies.qqq_credit_spread import store
    from tests.test_live_mode import _fresh_qqq_day
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    await _fresh_qqq_day()

    async def fund_fn(d):
        return fs(4, 4000.0)
    r, clock, fake = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "skipped" and "ENABLE_LIVE_ORDERS" in sess["reason"]
    assert fake.submits == [] and not r._manage_only


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_the_xsp_entry_is_skipped(leftover):
    from dataclasses import replace
    from tests.test_iron_fly_sim import D, P, FakeFeed, SimClock, TestExec, _clean, at, flat, make
    await _clean()
    try:
        clock = SimClock(at(D, 9, 0))
        feed = FakeFeed(clock, flat(600.0))
        runner = make(clock, feed, replace(P, entry_price_basis="mid"), equity=10_000,
                      executor=TestExec(feed, clock))
        s = await runner.run_session(D)
        assert s["status"] == "skipped" and "ENABLE_LIVE_ORDERS" in s["reason"]
    finally:
        await _clean()


# --- what it never blocks --------------------------------------------------------------------------
@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_a_qqq_close_is_sent(leftover, routed):  # noqa: F811
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    out = await AlpacaSpreadBroker("qqq_credit_spread").submit_spread(S, L, 1, 0.07, False)
    assert out["transmitted"] and [(m, p) for m, p, _ in routed] == [("POST", "/v2/orders")]
    assert {x["position_intent"] for x in routed[0][2]["legs"]} == {"buy_to_close", "sell_to_close"}


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_an_xsp_stop_is_sent(leftover, routed, monkeypatch):  # noqa: F811
    from app.strategies.iron_fly import store
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort

    async def session(key, day):
        return {"close_time": datetime.now(timezone.utc) + timedelta(hours=1)}
    monkeypatch.setattr(store, "get_session", session)
    port = AlpacaPort("xsp_iron_fly")
    assert port.routing_block() is None
    out = await port.submit({"symbol": "XSP261123C00600000", "side": "buy", "type": "stop_limit",
                             "stop_price": "3.25", "limit_price": "3.70",
                             "position_intent": "buy_to_close"}, "stop", 1)
    assert out["transmitted"], out
    ((method, path, body),) = routed
    assert (method, path, body["type"], body["position_intent"]) == (
        "POST", "/v2/orders", "stop_limit", "buy_to_close")


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_an_xsp_combo_close_and_a_cancel_are_sent(leftover, routed, monkeypatch):  # noqa: F811
    from app.broker import ledger
    from app.strategies.iron_fly import store
    from app.strategies.iron_fly.alpaca_executor import AlpacaPort
    short, long = "XSP261123C00600000", "XSP261123C00610000"

    async def session(key, day):
        return {"close_time": datetime.now(timezone.utc) + timedelta(hours=1)}

    async def held(*a, **k):
        return {short: -1, long: 1}
    monkeypatch.setattr(store, "get_session", session)
    monkeypatch.setattr(ledger, "app_net_positions", held)
    port = AlpacaPort("xsp_iron_fly")
    out = await port.submit({"order_class": "mleg", "limit_price": "2.50", "legs": [
        {"symbol": short, "side": "buy", "position_intent": "buy_to_close"},
        {"symbol": long, "side": "sell", "position_intent": "sell_to_close"}]}, "fly_close", 1)
    assert out["transmitted"], out
    await port.cancel("alp-9")
    writes = [c for c in routed if c[0] != "GET"]
    assert [(m, p) for m, p, _ in writes] == [("POST", "/v2/orders"), ("DELETE", "/v2/orders/alp-9")]
    assert {x["position_intent"] for x in writes[0][2]["legs"]} == {"buy_to_close", "sell_to_close"}


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_flatten_closes_the_apps_position(leftover, monkeypatch):
    from app.db.base import init_db
    from tests import test_flatten_alpaca as fl
    await init_db()
    s = get_settings()
    for k, v in (("apca_api_key_id", "PK"), ("apca_api_secret_key", "sk"),
                 ("apca_api_base_url", "https://paper-api.alpaca.markets")):
        monkeypatch.setattr(s, k, v)
    for k in ("_CANCEL_STEP", "_CANCEL_WAIT", "_FLATTEN_STEP", "_FLATTEN_WAIT"):
        monkeypatch.setattr(orders, k, 0.0)
    b = fl.Broker(orders=[fl._filled("e1", "tsys-e1", "AAPL", "buy", 10)],
                  positions=[fl._pos("AAPL", 10)])
    fl._mock(monkeypatch, b)
    await orders.flatten_all()
    (body,) = b.posts
    assert (body["symbol"], body["side"], body["qty"]) == ("AAPL", "sell", "10")


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_the_delivered_share_close_is_sent_at_the_open(leftover, broker, monkeypatch):  # noqa: F811
    from tests.test_kill_shares_at_open import OPEN_05, premarket_kill
    from tests.test_qqq_awaiting_expiry import _at
    await premarket_kill(broker, monkeypatch)
    _at(monkeypatch, OPEN_05)
    await ksc.execute_pending(OPEN_05)
    ((method, path, body),) = broker["writes"]
    assert (method, path, body["symbol"], body["side"], body["qty"]) == (
        "POST", "/v2/orders", "QQQ", "buy", "100")


# --- the alert ------------------------------------------------------------------------------------
@pytest.mark.parametrize("on, sent", [(True, 0), (False, 1)])
def test_the_live_service_alerts_once_at_startup(live_service, quiet_startup, alerts,  # noqa: F811
                                                 monkeypatch, on, sent):
    monkeypatch.setattr(get_settings(), "enable_live_orders", on)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is True       # it trades: closes, Kill
        assert not trader_lock.is_observer()
        got = [m for k, m in alerts if k == "account_mode_check"]
        assert len(got) == sent
        assert all("Delete the whole line, then restart through SYSTEM MAINTAINENCE" in m
                   and "Pause and the app's own stops still work. To get out, close at Alpaca." in m
                   for m in got)


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_a_failing_alert_never_stops_the_start(leftover, monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr("app.services.alerts.send_alert", broken)
    await am.alert_leftover_switch()


def test_only_account_mode_reads_the_leftover():
    from pathlib import Path
    root = Path(main.__file__).parent
    readers = {p.relative_to(root).as_posix() for p in root.rglob("*.py")
               if "enable_live_orders" in p.read_text()}
    assert readers == {"config.py", "broker/account_mode.py"}
