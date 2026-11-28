"""Equity and peak-to-trough drawdowns for fixed-size daily backtests."""

from decimal import Decimal


class BacktestEquity:
    def __init__(self, starting_dollars: int):
        self.initial = Decimal(starting_dollars)
        self.net_pnl = Decimal(0)
        self.peak = self.initial
        self.max_drawdown = Decimal(0)
        self.max_drawdown_pct = Decimal(0)

    def add(self, pnl: Decimal) -> None:
        self.net_pnl += pnl
        equity = self.initial + self.net_pnl
        self.peak = max(self.peak, equity)
        drawdown = equity - self.peak
        self.max_drawdown = min(self.max_drawdown, drawdown)
        self.max_drawdown_pct = min(self.max_drawdown_pct, 100 * drawdown / self.peak)

    def performance(self, *, unresolved: bool = False) -> dict:
        return {
            "initial_equity": float(self.initial),
            "ending_equity": None if unresolved else float(round(self.initial + self.net_pnl, 2)),
            "total_return_pct": None if unresolved else float(round(100 * self.net_pnl / self.initial, 2)),
            "max_drawdown_pct": None if unresolved else float(round(self.max_drawdown_pct, 2)),
        }
