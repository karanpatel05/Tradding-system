"""Alpaca's own expiration risk closes (origin=broker, broker_reason=options_expiration)
reduce the app ledger: reduce-only, capped, never open or flip a position.

Fixture shape follows the real 2026-12-03 order 4604fa14 (51 QQQ 669/668P closed by
Alpaca at 15:45:06 ET), as returned by GET /v2/orders?status=all&nested=true."""
import httpx
import pytest

from app.broker import alpaca_client as ac
from app.broker import ledger
from app.config import get_settings

SHORT, LONG = "QQQ261203P00669000", "QQQ261203P00668000"
AT = "2026-12-03T20:45:06.781386726Z"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")


@pytest.fixture(autouse=True)
def _no_confirmed_expiries(monkeypatch):
    """No QQQ expiry proofs unless a test sets them (keeps these tests off the DB)."""
    async def none(key, days):
        return {}, 0
    monkeypatch.setattr("app.strategies.qqq_credit_spread.store.expiry_adjustments", none)


def _orders(monkeypatch, orders):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(lambda req: httpx.Response(200, json=orders))
        return real(*a, **kw)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)


def _leg(sym, side, filled, *, filled_at=AT, origin="broker", reason="options_expiration",
         intent=None):
    return {"symbol": sym, "side": side, "filled_qty": str(filled), "qty": str(filled),
            "asset_class": "us_option", "filled_at": filled_at, "status": "filled",
            "position_intent": intent or f"{side}_to_close", "origin": origin,
            "broker_reason": reason, "source": None}


def _entry(coid, qty, at="2026-12-03T15:30:29Z"):
    """The app's tagged credit-spread entry: sell the short, buy the long."""
    return {"id": coid, "client_order_id": coid, "order_class": "mleg", "symbol": "",
            "status": "filled", "filled_qty": str(qty), "submitted_at": at, "filled_at": at,
            "legs": [{"symbol": SHORT, "side": "sell", "filled_qty": str(qty), "filled_at": at},
                     {"symbol": LONG, "side": "buy", "filled_qty": str(qty), "filled_at": at}],
            "origin": "client", "source": "access_key"}


def _broker_close(qty, *, origin="broker", reason="options_expiration", filled_at=AT,
                  coid="360b1d82-e68e-4cc4-9b34-f044d085db6b", oid="4604fa14"):
    return {"id": oid, "client_order_id": coid, "order_class": "mleg", "symbol": "",
            "order_type": "market", "type": "market", "status": "filled",
            "filled_qty": str(qty), "filled_avg_price": "0.08", "filled_at": filled_at,
            "submitted_at": "2026-12-03T20:45:06.63402661Z",
            "origin": origin, "broker_reason": reason, "source": None,
            "legs": [_leg(LONG, "sell", qty, filled_at=filled_at, origin=origin, reason=reason),
                     _leg(SHORT, "buy", qty, filled_at=filled_at, origin=origin, reason=reason)]}


@pytest.mark.asyncio
async def test_dec3_liquidation_retires_the_app_spread(monkeypatch):
    _orders(monkeypatch, [_broker_close(51), _entry("tsys-a", 50), _entry("tsys-b", 1)])
    assert await ledger.app_net_positions(include_expired=True) == {}
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_without_the_broker_close_the_legs_stay(monkeypatch):
    _orders(monkeypatch, [_entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.asyncio
async def test_broker_close_on_a_symbol_the_app_does_not_hold_is_ignored(monkeypatch):
    _orders(monkeypatch, [_broker_close(5)])
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_broker_close_larger_than_the_app_position_is_capped(monkeypatch):
    """Shared account: the excess belongs to someone else; never flip the app's sign."""
    _orders(monkeypatch, [_broker_close(80), _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_partial_broker_close_leaves_the_rest(monkeypatch):
    _orders(monkeypatch, [_broker_close(20), _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -31, LONG: 31}


@pytest.mark.asyncio
async def test_broker_close_in_the_same_direction_never_adds(monkeypatch):
    """A broker SELL of a contract the app is SHORT would grow the short: not ours."""
    close = _broker_close(10)
    close["legs"] = [_leg(SHORT, "sell", 10, intent="sell_to_close")]
    _orders(monkeypatch, [close, _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.parametrize("origin,reason", [("client", "options_expiration"),
                                           ("broker", "margin_call"), ("broker", None),
                                           (None, None)])
@pytest.mark.asyncio
async def test_other_untagged_orders_are_ignored(monkeypatch, origin, reason):
    _orders(monkeypatch, [_broker_close(51, origin=origin, reason=reason), _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.asyncio
async def test_broker_close_on_another_day_than_expiry_is_ignored(monkeypatch):
    _orders(monkeypatch, [_broker_close(51, filled_at="2026-12-02T20:45:06Z"),
                          _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.asyncio
async def test_broker_close_without_a_fill_time_is_ignored(monkeypatch):
    close = _broker_close(51, filled_at=None)
    _orders(monkeypatch, [close, _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.asyncio
async def test_app_orders_and_open_orders_never_include_a_broker_close(monkeypatch):
    working = _broker_close(51)
    working["status"] = "new"
    _orders(monkeypatch, [working, _broker_close(51, oid="b2"), _entry("tsys-a", 51)])
    assert [o["id"] for o in await ledger.app_orders("all")] == ["tsys-a"]
    open_orders, ids = await ledger.app_open_orders()
    assert open_orders == [] and ids == set()


@pytest.mark.asyncio
async def test_broker_close_is_applied_after_a_confirmed_expiry(monkeypatch):
    """Short liquidated by Alpaca, long expired (confirmed): the expiry proof retires the
    long first, then the broker close retires the short; nothing raises. (Today the QQQ
    expiry evidence turns Ambiguous on any broker fill, so this proof can't yet arrive;
    the test pins the ordering for when it can.)"""
    close = _broker_close(51)
    close["legs"] = [_leg(SHORT, "buy", 51)]
    _orders(monkeypatch, [close, _entry("tsys-a", 51)])

    async def adjustments(key, days):
        return {LONG: 51}, 0
    monkeypatch.setattr("app.strategies.qqq_credit_spread.store.expiry_adjustments", adjustments)
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_recovery_snapshot_is_clean_for_the_dec3_case(monkeypatch):
    """fetch_snapshot: no app-owned QQQ, so no 'account 0 < app-owned' issue."""
    from app.engine import reconciliation
    _orders(monkeypatch, [_broker_close(51), _entry("tsys-a", 50), _entry("tsys-b", 1)])

    async def no_positions():
        return {}
    monkeypatch.setattr(ledger, "account_positions", no_positions)

    async def none_pending():
        return {}
    monkeypatch.setattr("app.strategies.iron_fly.store.spy_expiry_pending", none_pending)
    async def no_delivery(**_):
        return ledger.SpyShareClose()
    monkeypatch.setattr(ledger, "reconcile_spy_share_close", no_delivery)

    async def no_open_orders():
        return [], set()
    monkeypatch.setattr(ledger, "app_open_orders", no_open_orders)
    snap = await reconciliation.fetch_snapshot()
    assert snap["positions"] == [] and snap["issues"] == []


@pytest.mark.asyncio
async def test_broker_expiration_fills_give_per_leg_prices(monkeypatch):
    close = _broker_close(51)
    close["legs"][0]["filled_avg_price"] = "0.06"     # 668P sold
    close["legs"][1]["filled_avg_price"] = "0.14"     # 669P bought back
    _orders(monkeypatch, [close, _entry("tsys-a", 51), _broker_close(3, origin="client")])
    fills = await ledger.broker_expiration_fills({"QQQ   261203P00669000", LONG, "XSP"})
    assert fills[SHORT].pop("legs") == [{"id": "4604fa14", "order_id": "4604fa14", "qty": 51}]
    assert fills[LONG].pop("legs") == [{"id": "4604fa14", "order_id": "4604fa14", "qty": -51}]
    assert fills[SHORT].pop("notional") == pytest.approx(51 * 0.14)   # unrounded |qty| x price
    assert fills[LONG].pop("notional") == pytest.approx(51 * 0.06)
    assert fills == {SHORT: {"qty": 51, "price": 0.14, "filled_at": AT, "order_ids": ["4604fa14"]},
                     LONG: {"qty": -51, "price": 0.06, "filled_at": AT, "order_ids": ["4604fa14"]}}
    assert await ledger.broker_expiration_fills({"QQQ261204P00669000"}) == {}


def _close_app(coid, qty, at):
    """A tagged buy-back of the spread (buy the short, sell the long)."""
    o = _entry(coid, qty, at=at)
    o["legs"] = [{"symbol": SHORT, "side": "buy", "filled_qty": str(qty), "filled_at": at},
                 {"symbol": LONG, "side": "sell", "filled_qty": str(qty), "filled_at": at}]
    return o


@pytest.mark.parametrize("q,short", [(51, 51), (60, 60), (20, 20)])
@pytest.mark.asyncio
async def test_tagged_close_after_the_broker_close_is_replayed_in_order(monkeypatch, q, short):
    """Entry x51 at 10:30, Alpaca's close x51 at 15:45, then a tagged buy-back of q at
    15:50 (would really open a reversed position): the ledger matches the account."""
    _orders(monkeypatch, [_close_app("tsys-late", q, "2026-12-03T20:50:00Z"),
                          _broker_close(51), _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: short, LONG: -short}


@pytest.mark.asyncio
async def test_tagged_open_after_the_broker_close_is_replayed_in_order(monkeypatch):
    _orders(monkeypatch, [_entry("tsys-late", 20, at="2026-12-03T20:50:00Z"),
                          _broker_close(51), _entry("tsys-a", 51)])
    assert await ledger.app_net_positions() == {SHORT: -20, LONG: 20}


@pytest.mark.asyncio
async def test_broker_close_before_the_app_opened_is_not_ours(monkeypatch):
    early = _broker_close(10, filled_at="2026-12-03T14:00:00Z")
    _orders(monkeypatch, [_entry("tsys-a", 51, at="2026-12-03T15:30:29Z"), early])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.asyncio
async def test_tagged_fill_without_a_time_leaves_the_position_visible(monkeypatch):
    entry = _entry("tsys-a", 51)
    entry.pop("filled_at")
    for leg in entry["legs"]:
        leg.pop("filled_at")
    assert "updated_at" not in entry
    _orders(monkeypatch, [_broker_close(51), entry])
    assert await ledger.app_net_positions() == {SHORT: -51, LONG: 51}


@pytest.mark.parametrize("price", [None, "", "0", "0.00"])
@pytest.mark.asyncio
async def test_broker_fill_without_a_price_raises(monkeypatch, price):
    close = _broker_close(51)
    close["legs"][1]["filled_avg_price"] = price
    close["legs"][0]["filled_avg_price"] = "0.06"
    _orders(monkeypatch, [close])
    with pytest.raises(ValueError):
        await ledger.broker_expiration_fills({SHORT})


@pytest.mark.asyncio
async def test_broker_buy_and_sell_on_one_symbol_raise(monkeypatch):
    a = _broker_close(5, oid="b1")
    a["legs"] = [dict(_leg(SHORT, "buy", 5), filled_avg_price="0.14")]
    b = _broker_close(2, oid="b2")
    b["legs"] = [dict(_leg(SHORT, "sell", 2), filled_avg_price="0.10")]
    _orders(monkeypatch, [a, b])
    with pytest.raises(ValueError):
        await ledger.broker_expiration_fills({SHORT})


@pytest.mark.asyncio
async def test_expiry_proof_and_broker_close_on_the_same_legs_never_reverse(monkeypatch):
    """Inconsistent evidence (a proof retiring both legs AND a broker close of both)
    must not invent a reversed spread."""
    _orders(monkeypatch, [_broker_close(51), _entry("tsys-a", 51)])

    async def adjustments(key, days):
        return {SHORT: -51, LONG: 51}, 0
    monkeypatch.setattr("app.strategies.qqq_credit_spread.store.expiry_adjustments", adjustments)
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_partly_filled_cancelled_entry_uses_its_last_update(monkeypatch):
    entry = _entry("tsys-a", 51)
    entry.pop("filled_at")
    for leg in entry["legs"]:
        leg.pop("filled_at")
    entry["status"] = "canceled"
    entry["updated_at"] = "2026-12-03T15:31:00Z"
    _orders(monkeypatch, [_broker_close(51), entry])
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_app_closes_the_rest_after_a_partial_liquidation(monkeypatch):
    """CODE REVIEWER's case: entry x2, Alpaca closes 1 at 15:45:06, the app closes the
    other 1 at 15:50:01. The account is flat, so the ledger must be too."""
    _orders(monkeypatch, [_close_app("tsys-close", 1, "2026-12-03T20:50:01Z"),
                          _broker_close(1), _entry("tsys-a", 2)])
    assert await ledger.app_net_positions(include_expired=True) == {}
    assert await ledger.app_net_positions() == {}



@pytest.mark.asyncio
async def test_a_broker_close_is_logged_once_not_on_every_read(monkeypatch, caplog):
    """The ledger is rebuilt on every read; the same broker close must not flood the log."""
    import logging
    monkeypatch.setattr(ledger, "_logged_once", set())
    _orders(monkeypatch, [_broker_close(51), _entry("tsys-a", 50), _entry("tsys-b", 1)])
    with caplog.at_level(logging.INFO, logger="trading.broker.ledger"):
        for _ in range(5):
            assert await ledger.app_net_positions() == {}
    info = [r for r in caplog.records if r.levelno >= logging.INFO and "retires" in r.getMessage()]
    assert len(info) == 2                    # one per leg (short and long), once each
    assert {r.getMessage().split(" of app-owned ")[1] for r in info} == {SHORT, LONG}


@pytest.mark.asyncio
async def test_repeated_reads_still_retire_the_legs(monkeypatch):
    """Logging once changes nothing about the positions."""
    monkeypatch.setattr(ledger, "_logged_once", set())
    _orders(monkeypatch, [_broker_close(20), _entry("tsys-a", 51)])
    for _ in range(3):
        assert await ledger.app_net_positions() == {SHORT: -31, LONG: 31}
