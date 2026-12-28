"""Range-edge in the strategy list, unable to trade (ADR-0032).

It has no worker, no orders, no quotes and no saved days. It is in the strategy list only: not
in ``account_mode.CAP_KEYS`` nor in ``fund_allocation.UNIT_CAPITAL``, so no other strategy's
cap, share or size sees it. The refusal below has no condition and no setting; the finished
strategy replaces this class."""
from __future__ import annotations

from app.strategies.base import BaseStrategy

NOT_FINISHED = ("Not finished: Emergency stop and the records don't cover a second QQQ "
                "strategy yet.")


class NotFinished(RuntimeError):
    def __init__(self) -> None:
        super().__init__(NOT_FINISHED)


class QqqRangeEdgeStrategy(BaseStrategy):
    key = "qqq_range_edge"
    name = "QQQ range-edge spread $1"
    ready = True                      # shown as a normal card, with the reason it is off
    category = "Options · 0DTE credit spread"
    universe = ("QQQ",)
    description = ("Not trading, and it can't be switched on yet. The plan: the same trade as the "
                   "QQQ first-hour spread, with the sold strike at the edge of the first hour's "
                   "range and always at least two strikes further out. Its strike and entry rules "
                   "are in the app and tested, but nothing uses them yet.")
    rules = ["Same day, same direction as the QQQ first-hour spread, $1 wide",
             "Sold strike: the first hour's low (puts) or high (calls), whole dollar",
             "Always at least two strikes further out than the first-hour spread",
             "Off: it can't be switched on until Emergency stop and the records cover it"]
    # Without this the page would offer the general share backtest, which fetches prices.
    backtest_note = "Its results are on the Backtests tab, computed outside this page."

    def activation_block_reason(self) -> str:
        return NOT_FINISHED

    def resume_block_reason(self) -> str:
        """A status saved as "on" becomes idle at the next start."""
        return NOT_FINISHED

    def execution_label(self) -> str:
        return "Not connected"

    async def sizing(self, state) -> dict:
        return {"method": "none", "editable": False, "amount": None, "budget": None,
                "applies_to_allocated_capital": False,
                "source": "nothing yet: the strategy isn't finished",
                "units": 0, "unit_label": "spread", "rule": None}

    async def run_live(self) -> None:
        raise NotFinished

    async def scan(self, universe: list[str]):
        raise NotFinished
