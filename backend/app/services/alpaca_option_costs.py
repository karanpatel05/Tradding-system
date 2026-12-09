"""Direct retail ETF option fills under Alpaca's November 17, 2026 fee schedule.

QQQ (user decision 2026-12-08, real fees) also pays the FINRA trading activity fee (TAF)
on sold contracts, which the schedule lists as $0 but Alpaca charges the paper account:
on 2026-12-07, 124 sold contracts cost $0.35 (alpaca-fees-2026-12-08.md in the team's
shared notes), matched to the cent at $0.00279 each. ``finra_taf=True`` adds it; SPY's
archived research keeps the schedule (its numbers and ``COST_MODEL`` are unchanged).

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


QQQ_COST_MODEL = {
    "schedule_date": "2026-11-17",
    "observed": "2026-12-07",            # the paper account's actual FEE activities
    "source_url": "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf",
    "description": (
        "The backtest uses the fees Alpaca actually charges on QQQ option fills, for every session. "
        f"Each option contract bought or sold accrues ${ORF_PER_CONTRACT} in exchange regulatory fees, "
        f"${OCC_PER_CONTRACT} in clearing fees and ${100 * CAT_PER_EQUIVALENT_SHARE:f} in audit trail fees. "
        "The SEC fee is $20.60 per $1 million of option sale proceeds, and the FINRA trading activity "
        f"fee is ${TAF_PER_CONTRACT_SOLD} per contract sold: Alpaca's November 17, 2026 schedule lists "
        "it as $0, but the paper account is charged it (December 7, 2026 fee activities). Broker "
        "commissions are $0. Each strategy is modeled as its own account. Each fee type is rounded "
        "up to the next cent on the daily total. Sessions priced before the TAF was added were "
        "re-priced with it once, so the whole history uses these rates."
    ),
}


def option_costs(*, buys: int, sells: int, sell_premium_usd: Decimal | float,
                 finra_taf: bool = False) -> tuple[Decimal, Decimal]:
    """Return broker commission and estimated pass-through fees for one session.

    sell_premium_usd is the gross proceeds of option sales including the
    contract multiplier. Buys and sells are counts of filled option contracts.
    Both strategies use standard 100-share ETF contracts. ``finra_taf`` adds the FINRA
    TAF on sold contracts that Alpaca actually charges (QQQ); off keeps the schedule.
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
        *((sells * TAF_PER_CONTRACT_SOLD,) if finra_taf else ()),
    )
    # The schedule sets broker commission and FINRA TAF to zero for these fills.
    return Decimal("0.00"), sum((fee.quantize(CENT, rounding=ROUND_CEILING) for fee in charges), Decimal("0.00"))
