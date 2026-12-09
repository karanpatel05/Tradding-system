from decimal import Decimal

from app.services.alpaca_option_costs import option_costs


def test_etf_option_pass_through_fees_round_each_daily_fee_separately():
    # Four fills, $600 in sales. ORF .06, OCC .10, CAT .01, SEC .02, TAF .01 (2 sold).
    assert option_costs(buys=2, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.20"))
    # A buy-only stop adds contract fees but contributes no SEC-sale proceeds.
    assert option_costs(buys=3, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.25"))
    assert option_costs(buys=0, sells=0, sell_premium_usd=0) == (Decimal(0), Decimal(0))


def test_matches_alpacas_actual_dec7_qqq_charges_to_the_cent():
    """The 12-07 paper day (alpaca-fees-2026-12-08.md): QQQ's 52-lot spread opened and
    closed, 208 contracts, 104 sold. Actual: OCC 5.20, ORF 3.12, plus its share of TAF,
    REG and CAT. TAF on 124 sold contracts (both strategies) was $0.35."""
    from app.services import alpaca_option_costs as c
    assert (124 * c.TAF_PER_CONTRACT_SOLD).quantize(c.CENT, rounding="ROUND_CEILING") == Decimal("0.35")
    _, fees = option_costs(buys=104, sells=104, sell_premium_usd=Decimal("10920"))
    assert Decimal("8.80") <= fees <= Decimal("9.10")
