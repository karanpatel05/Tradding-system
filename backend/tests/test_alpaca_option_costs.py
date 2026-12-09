from decimal import Decimal

from app.services.alpaca_option_costs import option_costs


def test_etf_option_pass_through_fees_round_each_daily_fee_separately():
    # Four fills, $600 in sales. ORF .06, OCC .10, CAT .01, SEC .02.
    assert option_costs(buys=2, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.19"))
    # A buy-only stop adds contract fees but contributes no SEC-sale proceeds.
    assert option_costs(buys=3, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.24"))
    assert option_costs(buys=0, sells=0, sell_premium_usd=0) == (Decimal(0), Decimal(0))


def test_qqq_adds_the_finra_taf_alpaca_actually_charges():
    """12-07 paper FEE activities (alpaca-fees-2026-12-08.md): 124 sold contracts, TAF
    $0.35. SPY (finra_taf off) keeps the schedule's numbers exactly."""
    from app.services import alpaca_option_costs as c
    assert (124 * c.TAF_PER_CONTRACT_SOLD).quantize(c.CENT, rounding="ROUND_CEILING") == Decimal("0.35")
    assert option_costs(buys=2, sells=2, sell_premium_usd=600, finra_taf=True) == (Decimal(0), Decimal("0.20"))
    assert option_costs(buys=2, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.19"))
    _, fees = option_costs(buys=104, sells=104, sell_premium_usd=Decimal("10920"), finra_taf=True)
    assert Decimal("8.80") <= fees <= Decimal("9.10")          # QQQ's ~$8.9 actual that day
    assert "$0.00279" in c.QQQ_COST_MODEL["description"]
    assert "FINRA trading activity fees are $0" in c.COST_MODEL["description"]   # SPY unchanged
