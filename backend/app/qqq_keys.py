"""The app's QQQ credit spreads (ADR-0032). Main, today's spread, is always first. Code that is
about QQQ spreads reads these instead of naming main. Imports nothing, so anything may read it."""
from __future__ import annotations

# The spreads with a cap and a share of the money. One added here also needs its entry in the
# strategy registry; until it has one, its cap is 0 (``account_mode.strategy_cap``).
QQQ_KEYS: tuple[str, ...] = ("qqq_credit_spread", "qqq_range_edge")

# Whose saved days the app counts, books and closes. Range-edge is here before it can trade,
# so a version gone back to still counts the days a newer one saved.
QQQ_RECORD_KEYS: tuple[str, ...] = ("qqq_credit_spread", "qqq_range_edge")

# The most spreads a day each of them may trade in live mode, whatever cap is saved. Raised one
# step and one strategy at a time; a key that isn't listed gets none. None lifts this.
QQQ_MOST: dict[str, int] | None = {"qqq_credit_spread": 2, "qqq_range_edge": 1}


def most(key: str) -> int | None:
    """The most for one of ``QQQ_KEYS``; None: no such limit."""
    return None if QQQ_MOST is None or key not in QQQ_KEYS else QQQ_MOST.get(key, 0)


def most_together() -> int | None:
    return None if QQQ_MOST is None else sum(QQQ_MOST.get(k, 0) for k in QQQ_KEYS)

# Not a strategy: the saved limit for all QQQ spreads together (services/qqq_pair.py).
QQQ_BOTH = "qqq_both"
