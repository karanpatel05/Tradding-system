from decimal import Decimal

from app.services.alpaca_option_costs import option_costs


def test_etf_option_pass_through_fees_round_each_daily_fee_separately():
    # Four fills, $600 in sales. ORF .06, OCC .10, CAT .01, SEC .02.
    assert option_costs(buys=2, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.19"))
    # A buy-only stop adds contract fees but contributes no SEC-sale proceeds.
    assert option_costs(buys=3, sells=2, sell_premium_usd=600) == (Decimal(0), Decimal("0.24"))
    assert option_costs(buys=0, sells=0, sell_premium_usd=0) == (Decimal(0), Decimal(0))
