"""Direct retail ETF option fills at the fees Alpaca actually charges.

The November 17, 2026 schedule's rates, plus the FINRA trading activity fee (TAF) on
sold contracts, which the schedule lists as $0 but the paper account is charged: real
fees (user decision 2026-12-08), matched to the cent against Alpaca's 2026-12-07 FEE
activities (alpaca-fees-2026-12-08.md in the team's shared notes: 124 sold contracts,
TAF $0.35).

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
TAF_PER_CONTRACT_SOLD = Decimal("0.00279")
COST_MODEL = {
    "schedule_date": "2026-12-07",
    "source_url": "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf",
    "description": (
        "The backtest uses the fees Alpaca actually charges on direct retail ETF option fills, for "
        "every session. "
        f"Each option contract bought or sold accrues ${ORF_PER_CONTRACT} in exchange regulatory fees, "
        f"${OCC_PER_CONTRACT} in clearing fees and ${100 * CAT_PER_EQUIVALENT_SHARE:f} in audit trail fees. "
        "The SEC fee is $20.60 per $1 million of option sale proceeds and the FINRA trading "
        f"activity fee ${TAF_PER_CONTRACT_SOLD} per contract sold, as Alpaca actually charged the "
        "paper account on December 7, 2026. Broker commissions are $0. Each strategy is modeled "
        "as its own account. Each fee type is rounded up to the next cent on the daily total."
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
        sells * TAF_PER_CONTRACT_SOLD,
    )
    # Broker commission is zero; TAF is charged although the schedule lists it as $0.
    return Decimal("0.00"), sum((fee.quantize(CENT, rounding=ROUND_CEILING) for fee in charges), Decimal("0.00"))
