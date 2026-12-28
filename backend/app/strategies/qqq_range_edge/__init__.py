"""QQQ range-edge (ADR-0032): a second QQQ credit spread beside today's, off until the user
switches it on, and refusing that while anything in ``strategy.NOT_READY`` is missing."""
from app.strategies.qqq_range_edge.strategy import QqqRangeEdgeStrategy

__all__ = ["QqqRangeEdgeStrategy"]
