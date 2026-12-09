"""Read-only legacy SPY iron fly data the app ledger still needs (ADR-0013).

The SPY iron fly is removed from the app, but Alpaca's order history keeps its tagged
fills forever and the ledger replays that whole history. A physical expiration has no
order, so its retirement exists only as the confirmed expiry proof stored in the kept
SPY session rows (``xsp_fly_sessions``, strategy_key ``spy_iron_fly``). Without this
reader every past expired SPY leg would reappear as a live position, and the tagged
sells of shares delivered at expiry would show as a phantom short SPY stock position
that recovery would report and the kill switch would try to buy back.

No new SPY expiries can occur (the strategy can't run), so these adjustments are
frozen. This module never writes.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import IronFlySession

KEY = "spy_iron_fly"


async def spy_expiry_adjustments(days: set[date]) -> tuple[dict[str, int], int]:
    """Signed option contracts retired by confirmed expiry proofs on ``days``, and the
    SPY shares delivered by them (``_apply_expiry`` adds the shares to ``net["SPY"]``).

    Settled days count forever: the entry-side tagged fills stay in Alpaca's order
    history after broker processing, even once a delivered share lot was sold."""
    retired: dict[str, int] = {}
    shares = 0
    async with session_scope() as db:
        rows = (await db.execute(select(IronFlySession.legs, IronFlySession.reconciliation).where(
            IronFlySession.strategy_key == KEY, IronFlySession.mode == "alpaca_paper",
            IronFlySession.session_date.in_(days)))).all()
    for legs, reconciliation in rows:
        proof = (reconciliation or {}).get("expiry") or {}
        if proof.get("status") != "confirmed":
            continue
        shares += proof["shares"]
        for leg in legs:
            outcome = proof["legs"].get(leg["role"])
            if outcome:
                symbol = (leg.get("occ") or leg["symbol"]).replace(" ", "")
                qty = outcome["quantity"] * (1 if leg["action"] == "BUY" else -1)
                retired[symbol] = retired.get(symbol, 0) + qty
    return retired, shares
