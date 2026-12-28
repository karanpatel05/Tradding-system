"""Which orders at Alpaca count as the user's own close of the app's spread (part H)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.strategies.qqq_credit_spread import hand_closes as H

S, L = "QQQ991231P00400000", "QQQ991231P00399000"
OPENED = datetime(2099, 12, 31, 15, 30, tzinfo=timezone.utc)
LATER = (OPENED + timedelta(hours=3)).isoformat().replace("+00:00", "Z")


def order(oid, sym, side, qty=1, px="0.50", status="filled", at=LATER, coid=None, **more):
    return {"id": oid, "client_order_id": coid or f"web-{oid}", "symbol": sym, "side": side,
            "qty": str(qty), "filled_qty": str(qty), "filled_avg_price": px, "status": status,
            "filled_at": at, "legs": None, **more}


def both(qty=1):
    return [order("h1", S, "buy", qty), order("h2", L, "sell", qty, "0.20")]


def judge(orders, n=1, account=None, **more):
    return H.judge(orders, short=S, long=L, opened_at=OPENED, held={"short": n, "long": n},
                   account=account, **more)


@pytest.mark.parametrize("account", [None, {"short": 0, "long": 0}])
def test_both_legs_closed(account):
    found = judge(both(), account=account)
    assert found.state == "closed" and found.price("short") == 0.5 and found.price("long") == 0.2


def test_one_spread_order_counts_by_its_legs():
    legs = [dict(o, id=f"h-{i}") for i, o in enumerate(both())]
    parent = {"id": "h", "client_order_id": "web-h", "order_class": "mleg", "symbol": "",
              "status": "filled", "legs": legs}
    found = judge([parent])
    assert found.state == "closed" and {f.leg_id for f in found.fills} == {"h-0", "h-1"}


def test_a_part_in_several_orders_has_one_average_price():
    orders = [order("a", S, "buy", 1, "0.40"), order("b", S, "buy", 3, "0.60"),
              order("c", L, "sell", 4, "0.10")]
    found = judge(orders, n=10, account={"short": -6, "long": 6})
    assert found.state == "closed" and found.qty("short") == 4 and found.price("short") == 0.55


def test_an_empty_account_alone_proves_nothing():
    assert judge([], account={"short": 0, "long": 0}).state == "none"


@pytest.mark.parametrize("orders", [
    [order("x", S, "buy", coid="tsys-qqq_credit_spread-QQQ-1")],
    [order("x", S, "buy", origin="broker", broker_reason="options_expiration")],
    [order("x", "QQQ991231P00300000", "buy")],
    [dict(order("x", S, "buy"), status="canceled", filled_qty="0")],
    [order("x", L, "buy")],                                      # the user's own trade, no close
    [order("x", S, "buy", at=(OPENED - timedelta(hours=1)).isoformat())]])
def test_what_is_counted_elsewhere_or_did_nothing_is_left_out(orders):
    assert judge(orders).state == "none"


@pytest.mark.parametrize("change", [
    {"side": "sell"},                                            # opens more of the short
    {"filled_avg_price": None}, {"filled_avg_price": "nan"}, {"filled_avg_price": "0"},
    {"status": "replaced"},
    {"id": None},
    {"filled_qty": "0.5"}, {"filled_at": None}])
def test_what_cannot_be_explained_is_refused(change):
    assert judge([{**both()[0], **change}, both()[1]]).state == "refused"


def test_more_than_the_app_holds_is_refused():
    assert judge(both(2)).state == "refused"


def test_an_account_that_does_not_fit_is_refused():
    assert judge(both(), account={"short": -1, "long": 0}).state == "refused"


@pytest.mark.parametrize("status", ["new", "partially_filled", "pending_cancel"])
def test_a_working_order_is_waited_for(status):
    assert judge([{**both()[0], "status": status}, both()[1]]).state == "wait"


def test_a_part_filled_then_cancelled_order_counts_its_fill():
    o = {**order("a", S, "buy", 2), "qty": "5", "status": "canceled"}
    found = judge([o], n=5, account={"short": -3, "long": 5})
    assert found.state == "closed" and (found.qty("short"), found.qty("long")) == (2, 0)


def test_what_was_booked_before_is_not_counted_again():
    found = judge(both(), booked={"h1", "h2"})
    assert found.state == "none"


def test_a_spread_that_is_still_there_whole_was_not_closed():
    """The user closed contracts of their own in the same series."""
    assert judge(both(), account={"short": -1, "long": 1}).state == "none"
    assert judge(both(), account={"short": -1, "long": 3}).state == "none"


@pytest.mark.parametrize("filled, state", [("0", "none"), ("1", "wait")])
def test_an_order_filled_in_part_so_far_is_noticed_too(filled, state):
    o = {**order("a", S, "buy", 3), "status": "partially_filled", "filled_qty": filled}
    assert judge([o], n=3).state == state


def test_a_missing_price_still_says_what_was_closed():
    found = judge([{**both()[0], "filled_avg_price": None}, both()[1]])
    assert found.state == "refused" and found.counted and found.price("short") is None
    assert (found.qty("short"), found.qty("long")) == (1, 1) and found == judge(
        [{**both()[0], "filled_avg_price": None}, both()[1]])


def test_a_replaced_order_without_a_fill_changes_nothing():
    old = {**both()[0], "id": "old", "status": "replaced", "filled_qty": "0"}
    assert judge([old, *both()]).state == "closed"


def test_a_replaced_spread_order_with_a_fill_is_refused():
    legs = [dict(o, id=f"h-{i}") for i, o in enumerate(both())]
    parent = {"id": "h", "client_order_id": "web-h", "order_class": "mleg", "symbol": "",
              "status": "replaced", "legs": legs}
    assert judge([parent]).state == "refused"


EARLIER = (OPENED - timedelta(minutes=5)).isoformat()


@pytest.mark.parametrize("status", ["calculated", "something new"])
@pytest.mark.parametrize("parts", ["both", "one"])
def test_a_filled_close_in_a_state_the_app_does_not_know_is_waited_for(status, parts):
    """Never "nothing was closed": the day would pass as held, with a wrong result."""
    orders = both() if parts == "both" else both()[:1]
    assert judge([{**o, "status": status} for o in orders]).state == "wait"


@pytest.mark.parametrize("change", [
    {"status": "replaced"}, {"id": None}, {"filled_qty": "0.5"}, {"status": "calculated"},
    {"status": "partially_filled"}])
@pytest.mark.parametrize("why", ["before the entry", "not a close"])
def test_the_users_other_trades_never_turn_a_held_day_into_a_closed_one(change, why):
    other = (order("x", L, "sell", at=EARLIER) if why == "before the entry" else order("x", L, "buy"))
    assert judge([{**other, **change}]).state == "none"


def test_with_a_close_the_users_other_trades_still_count():
    other = order("x", L, "buy", at=EARLIER, status="replaced")
    assert judge([other, *both()]).state == "refused"


def test_several_fills_keep_their_exact_cost():
    orders = [order("a", S, "buy", 1, "0.50"), order("b", S, "buy", 2, "0.51"), order("c", L, "sell", 3, "0.20")]
    found = judge(orders, n=3)
    assert found.price("short") == 0.5067 and round(found.cost("short") * 100, 6) == 152
