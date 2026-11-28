"""Equity and peak-to-trough drawdowns for fixed-size daily backtests."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal


class BacktestEquity:
    def __init__(self, starting_dollars: int):
        self.initial = Decimal(starting_dollars)
        self.net_pnl = Decimal(0)
        self.annual_pnl: dict[int, Decimal] = defaultdict(Decimal)
        self.peak = self.initial
        self.max_drawdown = Decimal(0)
        self.max_drawdown_pct = Decimal(0)

    def add(self, day: date, pnl: Decimal) -> None:
        self.net_pnl += pnl
        self.annual_pnl[day.year] += pnl
        equity = self.initial + self.net_pnl
        self.peak = max(self.peak, equity)
        drawdown = equity - self.peak
        self.max_drawdown = min(self.max_drawdown, drawdown)
        self.max_drawdown_pct = min(self.max_drawdown_pct, 100 * drawdown / self.peak)

    def performance(self, through: date, *, unresolved_dates: Sequence[str] = ()) -> dict:
        year = through.year
        ytd_unresolved = any(date.fromisoformat(day).year == year for day in unresolved_dates)
        return {
            "initial_equity": float(self.initial),
            "ending_equity": None if unresolved_dates else float(round(self.initial + self.net_pnl, 2)),
            "total_return_pct": None if unresolved_dates else float(round(100 * self.net_pnl / self.initial, 2)),
            "max_drawdown_pct": None if unresolved_dates else float(round(self.max_drawdown_pct, 2)),
            "ytd_year": year,
            "ytd_pnl": None if ytd_unresolved else float(round(self.annual_pnl.get(year, Decimal(0)), 2)),
        }
