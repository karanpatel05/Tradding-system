"""Direct retail ETF option fills under Alpaca's November 17, 2026 fee schedule.

Use one standalone account per backtest. Sum each fee type over the strategy's
option fills for a session before rounding that fee up, as on schedule page 4.
Rates are pinned for reproducibility across the entire backtest.
https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf
"""
from decimal import Decimal, ROUND_CEILING


CENT = Decimal("0.01")
ORF_PER_CONTRACT = Decimal("0.015")
OCC_PER_CONTRACT = Decimal("0.025")
CAT_PER_EQUIVALENT_SHARE = Decimal("0.000003")
SEC_PER_DOLLAR_SOLD = Decimal("0.0000206")
COST_MODEL = {
    "schedule_date": "2026-11-17",
    "source_url": "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf",
    "description": (
        "The backtest uses Alpaca’s November 17, 2026 direct retail ETF option rates for every session. "
        f"Each option contract bought or sold accrues ${ORF_PER_CONTRACT} in exchange regulatory fees, "
        f"${OCC_PER_CONTRACT} in clearing fees and ${100 * CAT_PER_EQUIVALENT_SHARE:f} in audit trail fees. "
        "The SEC fee is $20.60 per $1 million of option sale proceeds. Broker commissions and FINRA "
        "trading activity fees are $0. Each strategy is modeled as its own account. Each fee type "
        "is rounded up to the next cent on the daily total."
    ),
}


def option_costs(*, buys: int, sells: int, sell_premium_usd: Decimal | float) -> tuple[Decimal, Decimal]:
    """Return broker commission and estimated pass-through fees for one session.

    sell_premium_usd is the gross proceeds of option sales including the
    contract multiplier. Buys and sells are counts of filled option contracts.
    Both strategies use standard 100-share ETF contracts.
    """
    sold = Decimal(str(sell_premium_usd))
    if buys < 0 or sells < 0 or not sold.is_finite() or sold < 0 or (sells == 0 and sold != 0):
        raise ValueError("Invalid option contract counts or sale proceeds")
    contracts = buys + sells
    charges = (
        contracts * ORF_PER_CONTRACT,
        contracts * OCC_PER_CONTRACT,
        contracts * 100 * CAT_PER_EQUIVALENT_SHARE,
        sold * SEC_PER_DOLLAR_SOLD,
    )
    # The schedule sets broker commission and FINRA TAF to zero for these fills.
    return Decimal("0.00"), sum((fee.quantize(CENT, rounding=ROUND_CEILING) for fee in charges), Decimal("0.00"))
