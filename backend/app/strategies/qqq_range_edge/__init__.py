"""QQQ range-edge (ADR-0032): a second QQQ credit spread beside today's. In the app's strategy
list so the dashboard shows it, but not finished: it can't be switched on, and nothing calls
its strike and entry rules yet."""
from app.strategies.qqq_range_edge.strategy import QqqRangeEdgeStrategy

__all__ = ["QqqRangeEdgeStrategy"]
