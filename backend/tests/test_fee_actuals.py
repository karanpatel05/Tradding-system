"""Alpaca's actual fees split between strategies from the day's fills (ADR-0012),
checked against the real 2026-12-07 account day ($39.59, matched to cash). Only the
app's own fills are attributed: tagged orders (and their legs), kill-switch closes by
contract, and Alpaca's expiration closes up to the app quantity they retired."""
from datetime import date
from decimal import Decimal

import pytest

from app.services import fee_actuals as fa

DAY = date(2026, 12, 7)


def _fill(sym, side, qty, price, oid, t="2026-12-07T15:00:00Z"):
    return {"activity_type": "FILL", "symbol": sym, "side": side, "qty": str(qty),
            "price": str(price), "transaction_time": t, "order_id": oid}


def _leg(oid, sym, side, qty, at="2026-12-07T15:00:00Z"):
    return {"id": oid, "symbol": sym, "side": side, "filled_qty": str(qty), "filled_at": at}


# XSP: 4-leg mleg entry x10 (fills report the leg order ids) + one stop buy x10.
# QQQ: mleg entry (short 52, long 52) + mleg close.
XSP_ENTRY = {"id": "xe", "client_order_id": "tsys-xsp_iron_fly-XSP-aa11", "order_class": "mleg",
             "legs": [_leg("xe1", "XSP261207C00736000", "sell", 10),
                      _leg("xe2", "XSP261207P00736000", "sell", 10),
                      _leg("xe3", "XSP261207C00746000", "buy", 10),
                      _leg("xe4", "XSP261207P00726000", "buy", 10)]}
XSP_STOP = {"id": "xs", "client_order_id": "tsys-xsp_iron_fly-XSP261207C0-bb22",
            "symbol": "XSP261207C00736000", "side": "buy", "filled_qty": "10",
            "filled_at": "2026-12-07T16:00:00Z"}
QQQ_ENTRY = {"id": "qe", "client_order_id": "tsys-qqq_credit_spread-QQQ-cc33", "order_class": "mleg",
             "legs": [_leg("qe1", "QQQ261207P00669000", "sell", 52),
                      _leg("qe2", "QQQ261207P00668000", "buy", 52)]}
QQQ_CLOSE = {"id": "qc", "client_order_id": "tsys-qqq_credit_spread-QQQ-dd44", "order_class": "mleg",
             "legs": [_leg("qc1", "QQQ261207P00669000", "buy", 52, "2026-12-07T19:50:00Z"),
                      _leg("qc2", "QQQ261207P00668000", "sell", 52, "2026-12-07T19:50:00Z")]}
ORDERS = [XSP_ENTRY, XSP_STOP, QQQ_ENTRY, QQQ_CLOSE]
OWNERS = fa.fill_owners(ORDERS, [])

FILLS = [_fill("XSP261207C00736000", "sell_short", 10, 2.0, "xe1"),
         _fill("XSP261207P00736000", "sell_short", 10, 2.2, "xe2"),
         _fill("XSP261207C00746000", "buy", 10, 0.3, "xe3"),
         _fill("XSP261207P00726000", "buy", 10, 0.2, "xe4"),
         _fill("XSP261207C00736000", "buy", 10, 3.0, "xs"),
         _fill("QQQ261207P00669000", "sell_short", 52, 2.0, "qe1"),
         _fill("QQQ261207P00668000", "buy", 52, 1.6, "qe2"),
         _fill("QQQ261207P00669000", "buy", 52, 0.2, "qc1"),
         _fill("QQQ261207P00668000", "sell", 52, 0.1, "qc2"),
         _fill("AAPL", "buy", 1, 200.0, "zz", "2026-12-08T15:00:00Z")]       # another day


def _fee(i, sub, amount):
    return {"id": f"20261207000000000::{i}", "activity_type": "FEE", "activity_sub_type": sub,
            "date": "2026-12-07", "net_amount": str(-amount)}


FEES = ([_fee(f"icf{i}", "ICF", 5) for i in range(5)] + [_fee(f"epi{i}", "EPI", 0.7) for i in range(5)]
        + [_fee(f"occx{i}", "OCC", 0.25) for i in range(5)] + [_fee(f"occq{i}", "OCC", 1.3) for i in range(4)]
        + [_fee("orf", "ORF", 3.87), _fee("taf", "TAF", 0.35), _fee("reg", "REG", 0.34),
           _fee("cat", "CAT", 0.08)])


def test_the_dec7_day_splits_close_to_the_measured_rates():
    alloc = fa.allocate_day(FEES, FILLS, DAY, OWNERS)
    tot = fa.totals(alloc)
    assert round(sum(tot.values()), 2) == 39.59                       # nothing lost
    assert tot["xsp_iron_fly"] == pytest.approx(30.7, abs=0.15)       # ~0.61/contract x 50
    assert tot["qqq_credit_spread"] == pytest.approx(8.9, abs=0.15)   # ~0.043/contract x 208
    assert fa.UNATTRIBUTED not in tot
    # OCC and ORF are exactly per contract for both
    assert alloc["20261207000000000::orf"] == {"xsp_iron_fly": Decimal("0.75"),
                                                 "qqq_credit_spread": Decimal("3.12")}
    assert alloc["20261207000000000::icf0"] == {"xsp_iron_fly": Decimal("5.00")}


def test_every_row_splits_to_the_cent_and_sums_to_itself():
    for fid, split in fa.allocate_day(FEES, FILLS, DAY, OWNERS).items():
        fee = next(f for f in FEES if f["id"] == fid)
        assert sum(split.values()) == abs(Decimal(fee["net_amount"])).quantize(Decimal("0.01"))
        assert all(v == v.quantize(Decimal("0.01")) for v in split.values())


def test_an_untagged_fill_on_the_same_root_is_not_the_apps():
    """Another tool trading XSP on the shared account keeps its own share, index fees too."""
    other = _fill("XSP261207C00740000", "buy", 50, 1.0, "not-ours")
    alloc = fa.allocate_day([_fee("orf", "ORF", 1.50), _fee("icf", "ICF", 10.0)],
                            FILLS[:5] + [other], DAY, OWNERS)
    assert alloc["20261207000000000::orf"] == {"xsp_iron_fly": Decimal("0.75"),
                                                 fa.UNATTRIBUTED: Decimal("0.75")}
    assert alloc["20261207000000000::icf"] == {"xsp_iron_fly": Decimal("5.00"),
                                                 fa.UNATTRIBUTED: Decimal("5.00")}


def test_client_ids_name_their_strategy_and_kill_switch_closes_follow_the_contract():
    assert fa.strategy_of_client_id("tsys-qqq_credit_spread-QQQ-1a2b") == "qqq_credit_spread"
    assert fa.strategy_of_client_id("tsys-xsp_iron_fly-XSP-1a2b") == "xsp_iron_fly"
    assert fa.strategy_of_client_id("other-xsp_iron_fly-XSP") is None
    assert fa.strategy_of_client_id("tsys--XSP261207C00736000-1a2b") is None
    flatten = {"id": "fl", "client_order_id": "tsys--XSP261207P00736000-ee55",
               "symbol": "XSP261207P00736000", "side": "buy", "filled_qty": "10"}
    stray = {"id": "st", "client_order_id": "tsys--AAPL-ff66", "symbol": "AAPL"}
    owners = fa.fill_owners(ORDERS + [flatten, stray], [])
    assert owners.orders["fl"] == "xsp_iron_fly"
    assert "st" not in owners.orders


def test_a_broker_expiration_close_counts_only_the_app_quantity_it_retired():
    """Alpaca's 15:45 liquidation buys 80 of a short the app held 52 of: 52 are the app's."""
    entry = {"id": "q2", "client_order_id": "tsys-qqq_credit_spread-QQQ-9999", "order_class": "mleg",
             "legs": [_leg("q2s", "QQQ261207P00670000", "sell", 52, "2026-12-07T14:45:00Z")]}
    close = {"id": "bk", "client_order_id": "untagged", "origin": "broker",
             "broker_reason": "options_expiration", "symbol": "QQQ261207P00670000",
             "side": "buy", "filled_qty": "80", "filled_at": "2026-12-07T20:46:00Z",
             "asset_class": "us_option"}
    owners = fa.fill_owners([entry], [close])
    fills = [_fill("QQQ261207P00670000", "sell_short", 52, 1.0, "q2s", "2026-12-07T14:45:00Z"),
             _fill("QQQ261207P00670000", "buy", 80, 0.5, "bk", "2026-12-07T20:46:00Z")]
    bases = fa.fill_bases(fills, DAY, owners)
    assert bases["qqq_credit_spread"]["contracts"] == 104
    assert bases[fa.UNATTRIBUTED]["contracts"] == 28
    # the owners object is not consumed: a second pass gives the same answer
    assert fa.fill_bases(fills, DAY, owners) == bases


def test_index_fees_with_no_index_fills_and_unknown_types_are_never_guessed():
    qqq_only = FILLS[5:9]
    alloc = fa.allocate_day([_fee("icf", "ICF", 5), _fee("new", "XYZ", 1.0)], qqq_only, DAY, OWNERS)
    assert alloc["20261207000000000::icf"] == {fa.UNATTRIBUTED: Decimal("5.00")}
    assert alloc["20261207000000000::new"] == {fa.UNATTRIBUTED: Decimal("1.0")}


def test_fees_of_another_date_and_fills_of_another_day_are_ignored():
    other = {**_fee("x", "ORF", 9.0), "date": "2026-12-06"}
    assert fa.allocate_day([other], FILLS, DAY, OWNERS) == {}
    bases = fa.fill_bases(FILLS, DAY, OWNERS)
    assert fa.UNATTRIBUTED not in bases                               # AAPL was 12-08
