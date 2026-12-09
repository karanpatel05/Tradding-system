"""Alpaca's actual fees split between strategies from the day's fills (ADR-0012),
checked against the real 2026-12-07 account day ($39.59, matched to cash)."""
from datetime import date
from decimal import Decimal

import pytest

from app.services import fee_actuals as fa

DAY = date(2026, 12, 7)


def _fill(sym, side, qty, price, t="2026-12-07T15:00:00Z"):
    return {"activity_type": "FILL", "symbol": sym, "side": side, "qty": str(qty),
            "price": str(price), "transaction_time": t}


# XSP: 4-leg entry x10 (shorts sold) + one stop buy x10 = 5 fills, 50 contracts, 20 sold.
# QQQ: entry (sell short 52, buy long 52) + close (buy short 52, sell long 52) = 4 fills,
# 208 contracts, 104 sold.
FILLS = [_fill("XSP261207C00736000", "sell_short", 10, 2.0),
         _fill("XSP261207P00736000", "sell_short", 10, 2.2),
         _fill("XSP261207C00746000", "buy", 10, 0.3),
         _fill("XSP261207P00726000", "buy", 10, 0.2),
         _fill("XSP261207C00736000", "buy", 10, 3.0),
         _fill("QQQ261207P00669000", "sell_short", 52, 2.0),
         _fill("QQQ261207P00668000", "buy", 52, 1.6),
         _fill("QQQ261207P00669000", "buy", 52, 0.2),
         _fill("QQQ261207P00668000", "sell", 52, 0.1),
         _fill("AAPL", "buy", 1, 200.0, "2026-12-08T15:00:00Z")]         # another day


def _fee(i, sub, amount):
    return {"id": f"20261207000000000::{i}", "activity_type": "FEE", "activity_sub_type": sub,
            "date": "2026-12-07", "net_amount": str(-amount)}


FEES = ([_fee(f"icf{i}", "ICF", 5) for i in range(5)] + [_fee(f"epi{i}", "EPI", 0.7) for i in range(5)]
        + [_fee(f"occx{i}", "OCC", 0.25) for i in range(5)] + [_fee(f"occq{i}", "OCC", 1.3) for i in range(4)]
        + [_fee("orf", "ORF", 3.87), _fee("taf", "TAF", 0.35), _fee("reg", "REG", 0.34),
           _fee("cat", "CAT", 0.08)])


def test_the_dec7_day_splits_close_to_the_measured_rates():
    alloc = fa.allocate_day(FEES, FILLS, DAY)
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
    for fid, split in fa.allocate_day(FEES, FILLS, DAY).items():
        fee = next(f for f in FEES if f["id"] == fid)
        assert sum(split.values()) == abs(Decimal(fee["net_amount"])).quantize(Decimal("0.01"))
        assert all(v == v.quantize(Decimal("0.01")) for v in split.values())


def test_other_symbols_on_the_shared_account_keep_their_share():
    fills = FILLS[:5] + [_fill("AAPL260116C00200000", "buy", 50, 1.0)]   # someone else's
    alloc = fa.allocate_day([_fee("orf", "ORF", 1.50)], fills, DAY)
    assert alloc["20261207000000000::orf"] == {"xsp_iron_fly": Decimal("0.75"),
                                                 fa.UNATTRIBUTED: Decimal("0.75")}


def test_index_fees_with_no_index_fills_and_unknown_types_are_never_guessed():
    qqq_only = FILLS[5:9]
    alloc = fa.allocate_day([_fee("icf", "ICF", 5), _fee("new", "XYZ", 1.0)], qqq_only, DAY)
    assert alloc["20261207000000000::icf"] == {fa.UNATTRIBUTED: Decimal("5.00")}
    assert alloc["20261207000000000::new"] == {fa.UNATTRIBUTED: Decimal("1.0")}


def test_fees_of_another_date_and_fills_of_another_day_are_ignored():
    other = {**_fee("x", "ORF", 9.0), "date": "2026-12-06"}
    assert fa.allocate_day([other], FILLS, DAY) == {}
    bases = fa.fill_bases(FILLS, DAY)
    assert fa.UNATTRIBUTED not in bases                               # AAPL was 12-08


def test_symbol_roots_map_to_strategies():
    assert fa.strategy_of("XSP261207P00726000") == "xsp_iron_fly"
    assert fa.strategy_of("QQQ   261207P00669000") == "qqq_credit_spread"
    assert fa.strategy_of("SPY") == "spy_iron_fly"
    assert fa.strategy_of("AAPL260116C00200000") == fa.UNATTRIBUTED
