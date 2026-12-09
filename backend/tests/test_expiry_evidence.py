from copy import deepcopy
from datetime import date, datetime, timezone

import pytest

from app.strategies.iron_fly import expiry_evidence as evidence

DAY = "2026-12-01"
CALL = "SPY261201C00730000"
PUT = "SPY261201P00720000"


async def reconcile(session):
    return await evidence.reconcile_expiry(session, underlying="SPY", owner="spy_iron_fly",
                                           now=datetime(2026, 12, 2, tzinfo=timezone.utc))


def option(kind, symbol, qty, event_id):
    return {"id": event_id, "activity_type": kind, "date": DAY, "symbol": symbol,
            "qty": str(qty), "net_amount": "0", "status": "executed"}


def stock(qty, strike, event_id):
    return {**option("OPTRD", "SPY", qty, event_id), "price": str(strike),
            "net_amount": str(-qty * strike)}


@pytest.fixture
def account(monkeypatch):
    call = {"role": "short_call", "symbol": ".SPY261201C730", "occ": CALL, "right": "C",
            "strike": 730, "qty": 2, "exit_qty": 1, "action": "SELL"}
    put = {"role": "long_put", "symbol": ".SPY261201P720", "occ": PUT, "right": "P",
           "strike": 720, "qty": 2, "exit_qty": 0, "action": "BUY"}
    session = {"session_date": DAY, "mode": "alpaca_paper", "ticker": "SPY",
               "legs": [call, put], "fills": [
                   {"symbol": call["symbol"], "order_id": "combo", "side": "SELL", "qty": 2},
                   {"symbol": put["symbol"], "order_id": "combo", "side": "BUY", "qty": 2},
                   {"symbol": call["symbol"], "order_id": "stop", "side": "BUY", "qty": 1}]}
    orders = {
        "combo": {"id": "combo", "client_order_id": "tsys-spy_iron_fly-SPY-abc", "legs": [
            {"id": "sc", "symbol": CALL, "side": "sell", "filled_qty": "2"},
            {"id": "lp", "symbol": PUT, "side": "buy", "filled_qty": "2"}]},
        "stop": {"id": "stop", "client_order_id": "tsys-spy_iron_fly-SPY-def", "symbol": CALL,
                 "side": "buy", "filled_qty": "1"}}
    rows = [{"id": f"fill-{i}", "activity_type": "FILL", "symbol": sym, "order_id": oid,
             "side": side, "qty": str(qty)} for i, (sym, oid, side, qty) in enumerate([
                 (CALL, "combo", "sell", 2), (PUT, "lp", "buy", 2), (CALL, "stop", "buy", 1)])]
    positions = []
    monkeypatch.setattr(evidence.ac, "base_url", lambda: "https://paper-api.alpaca.markets")

    async def request(method, path, *, params=None):
        assert method == "GET"
        if path == "/v2/account/activities":
            return rows
        if path == "/v2/positions":
            return positions
        order_id = path.removeprefix("/v2/orders/")
        assert order_id in orders and params == {"nested": "true"}
        return orders[order_id]

    monkeypatch.setattr(evidence.ac, "request", request)
    return session, rows, positions, orders


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [None, "order_price", "missing_order_price", "fill_price", "missing_fill_price"])
async def test_interrupted_entry_requires_verified_weighted_basis(account, problem):
    session, rows, _, orders = account
    session["status"] = "expiry_pending"
    session["reconciliation"] = {"interrupted_entry": True}
    for fill in session["fills"]:
        fill["price"] = 1.5
    for order in [*orders["combo"]["legs"], orders["stop"]]:
        order["filled_avg_price"] = "1.50"
    for row in rows:
        row["price"] = "1.50"
    # The two short fills straddle the broker order's average.
    rows[0].update(qty="1", price="1.40")
    rows.append({**rows[0], "id": "another-fill", "price": "1.60"})
    if problem == "order_price":
        orders["combo"]["legs"][0]["filled_avg_price"] = "1.70"
    elif problem == "missing_order_price":
        del orders["combo"]["legs"][0]["filled_avg_price"]
    elif problem == "fill_price":
        rows[-1]["price"] = "1.80"
    elif problem == "missing_fill_price":
        del rows[1]["price"]
    rows.extend([option("OPEXP", CALL, 1, "expired-call"), option("OPEXP", PUT, -2, "expired-put")])
    result = await reconcile(session)
    assert result["status"] == ("ambiguous" if problem else "confirmed")


@pytest.mark.asyncio
async def test_mixed_expiry_and_physical_delivery_are_attributed_once(account):
    session, rows, _, _ = account
    rows += [option("OPASN", CALL, 1, "assign"), stock(-100, 730, "assign"),
             option("OPEXP", PUT, -1, "expire"),
             option("OPEXC", PUT, -1, "exercise"), stock(-100, 720, "stock2")]
    result = await reconcile(session)
    assert result["status"] == "confirmed"
    assert result["shares"] == -200 and result["cash"] == 145000
    assert result["legs"]["short_call"]["quantity"] == 1
    put = result["legs"]["long_put"]
    assert put["quantity"] == 2 and put["shares"] == -100 and put["cash"] == 72000
    assert [(e["type"], e["id"], e.get("stock_activity_id")) for e in put["events"]] == [
        ("OPEXP", "expire", None), ("OPEXC", "exercise", "stock2")]
    assert await reconcile(session) == result


@pytest.mark.asyncio
async def test_opening_short_sale_activity_matches_its_sell_leg(account):
    """Alpaca's FILL activity for an opening short sale says side "sell_short" while the
    order leg says "sell": it is the same fill, not an external one."""
    session, rows, _, _ = account
    rows[0]["side"] = "sell_short"
    rows += [option("OPASN", CALL, 1, "assign"), stock(-100, 730, "assign"),
             option("OPEXP", PUT, -2, "expire")]
    result = await reconcile(session)
    assert result["status"] == "confirmed", result.get("issues")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["wrong_side", "cash", "excess", "zero", "wrong_event",
                                 "manual", "ambiguous_delivery", "other_contract", "wrong_date"])
async def test_ambiguous_broker_evidence_cannot_be_booked(account, bad):
    session, rows, _, _ = account
    exp = option("OPEXP", PUT, -2, "expired")
    rows += [option("OPASN", CALL, 1, "assign"), stock(-100, 730, "sale"), exp]
    if bad == "wrong_side":
        exp["qty"] = "2"
    elif bad == "cash":
        exp["net_amount"] = "3"
    elif bad == "excess":
        exp["qty"] = "-3"
    elif bad == "zero":
        exp["qty"] = "0"
    elif bad == "wrong_event":
        exp["activity_type"] = "OPASN"
    elif bad == "manual":
        rows.append({**rows[0], "id": "foreign-fill", "side": "buy", "order_id": "liquidation"})
    elif bad == "ambiguous_delivery":
        rows.append(stock(-100, 730, "second-sale"))
    elif bad == "other_contract":
        rows.append(option("OPEXC", "SPY261204P00730000", -1, "unrelated-exercise"))
    elif bad == "wrong_date":
        exp["date"] = "2026-11-30"
    result = await reconcile(session)
    assert result["status"] == "ambiguous" and not result["legs"] and result["issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap", ["missing_expiry", "unposted_expiry", "missing_stock", "missing_fill"])
async def test_publication_gap_cannot_hide_excess_expired_contracts(account, gap, reverse):
    session, rows, _, _ = account
    if reverse:
        session["legs"].reverse()
    if gap == "unposted_expiry":
        rows.append({**option("OPEXP", CALL, 1, "pending"), "status": "pending"})
    elif gap == "missing_stock":
        rows.append(option("OPASN", CALL, 1, "assignment"))
    elif gap == "missing_fill":
        rows.pop(0)
    rows.append(option("OPEXP", PUT, -3, "too-many"))
    result = await reconcile(session)
    assert result["status"] == "ambiguous" and result["legs"] == {}
    assert PUT in result["issues"][0]


@pytest.mark.asyncio
async def test_missing_stock_record_does_not_hide_excess_on_same_contract(account):
    session, rows, _, _ = account
    rows.extend([option("OPASN", CALL, 1, "no-stock"), option("OPEXP", CALL, 1, "excess")])
    result = await reconcile(session)
    assert result["status"] == "ambiguous" and CALL in result["issues"][0]


@pytest.mark.asyncio
async def test_excess_trade_activity_is_ambiguous_while_expirations_are_pending(account):
    session, rows, _, _ = account
    rows.append({**rows[0], "id": "extra-fill"})
    result = await reconcile(session)
    assert result["status"] == "ambiguous" and CALL in result["issues"][0]


@pytest.mark.asyncio
async def test_absence_of_option_position_or_pending_stock_record_is_not_settlement(account):
    session, rows, positions, orders = account
    assert (await reconcile(session))["status"] == "pending"
    rows += [option("OPASN", CALL, 1, "assign"), option("OPEXP", PUT, -2, "expired")]
    assert (await reconcile(session))["status"] == "pending"
    rows.append(stock(-100, 730, "stock"))
    positions.append({"symbol": PUT, "qty": "1"})
    assert (await reconcile(session))["status"] != "confirmed"
    positions.clear()
    orders["combo"]["client_order_id"] = "manual-order"
    assert (await reconcile(session))["status"] == "ambiguous"


def test_offsetting_stock_deliveries_require_both_broker_cash_amounts():
    wing = "SPY261201C00740000"
    legs = {CALL: ({"role": "short_call", "action": "SELL"}, 1),
            wing: ({"role": "long_call", "action": "BUY"}, 1)}
    rows = [option("OPASN", CALL, 1, "body"), stock(-100, 730, "sale"),
            option("OPXRC", wing, -1, "wing"), stock(100, 740, "purchase")]
    result = evidence._match_lifecycle(legs, rows, [], date.fromisoformat(DAY), underlying="SPY")
    assert result["shares"] == 0 and result["cash"] == -1000
    rows[1]["net_amount"] = "74000"
    with pytest.raises(evidence.Pending):
        evidence._match_lifecycle(legs, rows, [], date.fromisoformat(DAY), underlying="SPY")


@pytest.mark.asyncio
async def test_all_worthless_and_starting_before_the_close(account):
    session, rows, _, _ = account
    rows += [option("OPEXP", CALL, 1, "expire-short"), option("OPEXP", PUT, -2, "expire-long")]
    session["close_time"] = f"{DAY}T16:00:00-05:00"
    early = datetime.fromisoformat(f"{DAY}T15:59:00-05:00")
    assert (await evidence.reconcile_expiry(session, underlying="SPY", owner="spy_iron_fly",
                                         now=early))["status"] == "pending"
    result = await reconcile(session)
    assert result["status"] == "confirmed"
    assert result["cash"] == result["shares"] == 0


@pytest.mark.asyncio
async def test_documented_sibling_group_rfc3339_and_broker_correction(account):
    session, rows, _, _ = account
    assignment = {**option("OPASN", CALL, 1, "opt"), "group_id": "broker-pair",
                  "date": f"{DAY}T00:00:00Z", "status": "correct"}
    sale = {**stock(-100, 730, "stock-id"), "group_id": "broker-pair", "currency": "USD"}
    unrelated = {**stock(-100, 730, "different-sale"), "group_id": "different-pair"}
    canceled = {**option("OPASN", CALL, 1, "original"), "status": "canceled"}
    rows.extend([assignment, sale, unrelated, canceled, option("OPEXP", PUT, -2, "exp")])
    result = await reconcile(session)
    assert result["status"] == "confirmed"
    assigned, = result["legs"]["short_call"]["events"]
    assert (assigned["stock_activity_id"], assigned["date"], assigned["group_id"]) == (
        "stock-id", DAY, "broker-pair")
    # A numeric match never overrides the broker's incompatible sibling links.
    sale["group_id"] = "different-pair"
    assert (await reconcile(session))["status"] != "confirmed"


@pytest.mark.asyncio
async def test_missing_execution_status_never_confirms_from_an_empty_position(account):
    session, rows, _, _ = account
    expiry = option("OPEXP", PUT, -2, "expiry")
    expiry.pop("status")
    rows.extend([option("OPEXP", CALL, 1, "other-expiry"), expiry])
    assert (await reconcile(session))["status"] == "pending"


@pytest.mark.asyncio
async def test_pages_preserve_option_and_stock_activities_with_shared_ids(monkeypatch):
    first = [option("OPEXP", PUT, -1, str(i)) for i in range(99)]
    first.append(option("OPASN", CALL, 1, "last"))
    second = [stock(-100, 730, "last"), deepcopy(first[0])]
    calls = []

    async def request(method, path, *, params):
        assert method == "GET" and path == "/v2/account/activities"
        calls.append(params.copy())
        return second if params.get("page_token") else first

    monkeypatch.setattr(evidence.ac, "request", request)
    now = datetime.now(timezone.utc)
    activities = await evidence._activities(now, now)
    assert len(activities) == 101 and calls[1]["page_token"] == "last"
    assert calls[0]["until"] == calls[1]["until"]
