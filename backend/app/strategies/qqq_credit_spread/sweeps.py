"""Pricing one Alpaca expiration-liquidation sweep from its running totals.

``ledger.broker_expiration_fills`` reports Alpaca's broker-origin fills per leg as a
running total over every sweep so far: an abs quantity, a 4-dp average price and
(since this module) the unrounded ``notional``. The runner and the expiry reconciler
book each new sweep at its own price, backed out of those totals and of the totals
last booked (``data["broker_liquidation"]``: ``{role}_qty`` / ``{role}_notional`` /
``{role}_price``, role "short" or "long")."""
from __future__ import annotations


def sweep_price(fill: dict, prior: dict | None, role: str) -> float:
    """This sweep's own fill price for one leg. Uses the unrounded notionals when both
    are known (a 4-dp average times a large quantity can be off by ~$0.005 x qty,
    which a small later sweep would carry whole), else the averages. With nothing
    booked before it, the sweep's price is the running average itself."""
    prior = prior or {}
    q_now, p_now = abs(int(fill["qty"])), float(fill["price"])
    q_prior = abs(int(prior.get(f"{role}_qty", prior.get("qty")) or 0))
    if q_prior <= 0 or q_now <= q_prior:
        return p_now
    n_now, n_prior = fill.get("notional"), prior.get(f"{role}_notional")
    if n_now is not None and n_prior is not None:
        total_now, total_prior = float(n_now), float(n_prior)
    elif prior.get(f"{role}_price") is not None:
        total_now, total_prior = p_now * q_now, float(prior[f"{role}_price"]) * q_prior
    else:
        return p_now
    return round(max(0.0, (total_now - total_prior) / (q_now - q_prior)), 4)
