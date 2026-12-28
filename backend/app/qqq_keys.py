"""The app's QQQ credit spreads (ADR-0032). Main, today's spread, is always first. Code that is
about QQQ spreads reads these instead of naming main. Imports nothing, so anything may read it."""
from __future__ import annotations

# Whose saved days, positions and shares the app counts, books and closes. Range-edge is here
# before it can trade, so a version gone back to still counts the days a newer one saved.
QQQ_KEYS: tuple[str, ...] = ("qqq_credit_spread", "qqq_range_edge")

# Who has a cap and a share of the money. Only these can open anything.
QQQ_TRADED: tuple[str, ...] = ("qqq_credit_spread",)

# Not a strategy: the saved limit for all QQQ spreads together (services/qqq_pair.py).
QQQ_BOTH = "qqq_both"
