"""Range-edge (ADR-0032): main's strategy with its own key, days, orders and strikes.

It is a second instance of main's runner. What differs: before it enters it asks its gate
(``gate.RangeEdgeGate``), it reads its orders half as often as main, its texts carry its own
name, and it is off with cap 0 and 0% of the money until the user changes that."""
from __future__ import annotations

import ast
import json
import logging
from dataclasses import replace
from pathlib import Path

from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

logger = logging.getLogger("trading.qqq_range_edge")

SHORT_NAME = "QQQ edge"              # in alerts and Journal lines
# This version holds, watches and books range-edge's spreads itself, so an app that goes back to it may
# have some (scripts/range_edge_rollback.py reads this line; tests/test_range_edge_switch.py shows it).
MANAGES_RANGE_EDGE = True
APP = Path(__file__).parents[2]


def _says(file: Path, name: str):
    """What ``name`` is set to at the top of ``file``, or None. Read, not imported: that would load
    the broker."""
    try:
        for x in ast.parse(file.read_text()).body:
            names = x.targets if isinstance(x, ast.Assign) else [x.target] if isinstance(x, ast.AnnAssign) else []
            if any(isinstance(n, ast.Name) and n.id == name for n in names):
                return ast.literal_eval(x.value)
    except (OSError, SyntaxError, TypeError, ValueError):
        pass                                     # can't be read: it still refuses
    return None


def _missing(app: Path = APP) -> tuple[str, ...]:
    """What this version still lacks. ``BOOKS_CLOSES_FOR`` names the strategies whose closes at
    Alpaca are booked, ``LOST_ORDERS_FOR`` those whose entry orders are still found when they land
    after a lost reply; a version for main alone hasn't got range-edge there. The old Emergency
    stop knew only main. Partly filled entries of several spreads aren't recorded right yet, but can't happen:
    ``qqq_keys.QQQ_MOST`` allows 1. Don't raise that before they are."""
    main = QqqCreditSpreadStrategy.key                 # its folder has the same name
    books = _says(app / "strategies" / main / "hand_closes.py", "BOOKS_CLOSES_FOR")
    lost = _says(app / "strategies" / main / "runner.py", "LOST_ORDERS_FOR")
    gone = _says(app / "routers" / "dashboard.py", "EMERGENCY_STOP_REMOVED")

    def names_it(keys) -> bool:
        return isinstance(keys, (tuple, list)) and "qqq_range_edge" in keys
    return ((() if names_it(books) else ("booking of a spread closed at Alpaca",))
            + (() if names_it(lost) else ("finding an entry order that lands after a lost reply",))
            + (() if gone is True else ("removal of the old Emergency stop on the server",)))


# While anything stands here it can't be switched on. Empty: the user can switch it on, once it
# has a cap and a share.
NOT_READY: tuple[str, ...] = _missing()


class NotReady(RuntimeError):
    pass


class QqqRangeEdgeStrategy(QqqCreditSpreadStrategy):
    key = "qqq_range_edge"
    name = "QQQ range-edge spread $1"
    called = SHORT_NAME
    off_by_default = True
    after_kill_reconcile = None      # nothing for it there
    description = ("The same trade as the QQQ first-hour spread, sold further away from the price: at the "
                   "edge of the first hour's range. Both can trade on the same day.")
    rules = [
        "QQQ only, $1 wide, same-day expiry, same direction as the first-hour spread.",
        "Sold strike: the first hour's low, rounded down (puts), or its high, rounded up (calls); always at "
        "least two strikes further out than the first-hour spread.",
        "Enters once the first-hour spread's entry is finished, or from 10:31 if there is enough buying "
        "power for both. Until 15:00 it waits rather than skip the day.",
        "Size: its share of the money, at most its own cap and what the limit for both leaves.",
        "Held to expiry, like the first-hour spread.",
    ]
    entry_logic = "After the first-hour spread's entry, or from 10:31 ET."
    exit_logic = "Held to expiry at 16:00 ET (13:00 on half days). No close order."
    backtest_note = "Its results are on the Backtests tab, computed outside this page."

    # --- may it run ---------------------------------------------------------------------
    @staticmethod
    def not_ready() -> str | None:
        return f"Range-edge isn't ready yet. Still to come: {'; '.join(NOT_READY)}." if NOT_READY else None

    def activation_block_reason(self) -> str | None:
        if (why := self.not_ready() or super().activation_block_reason()):
            return why
        from app.broker import account_mode
        from app.services.fund_allocation import known_percent
        if account_mode.strategy_cap(self.key) == 0:
            return "Its cap is 0. Set a cap first."
        share = known_percent(self.key)
        if share is None:
            return "Its share of the money can't be read yet. Try again in a moment."
        return "Its share of the money is 0%. Give it a share first." if share <= 0 else None

    def resume_block_reason(self) -> str | None:
        """A saved "on" becomes idle at the next start while it isn't ready."""
        return self.not_ready() or super().resume_block_reason()

    def execution_label(self) -> str:
        return "Not connected" if NOT_READY else super().execution_label()

    async def run_live(self) -> None:
        if (why := self.not_ready()):
            raise NotReady(why)
        await super().run_live()

    async def manage_existing(self) -> None:
        """Only for a day it really holds; with none, it just ends as stopped."""
        if await self.has_unfinished_session():
            await super().manage_existing()
        else:
            await self._finish_pause()

    # --- the second instance --------------------------------------------------------------
    @property
    def params(self) -> QqqSpreadParams:
        """Main's settings; its orders are read half as often."""
        p = super().params
        return replace(p, hold_seconds=2 * p.hold_seconds, poll_steps=tuple(2 * s for s in p.poll_steps))

    def build_runner(self):
        from app.strategies.qqq_range_edge.gate import RangeEdgeGate
        return self._runner(name=SHORT_NAME,
                            gate=lambda clock: RangeEdgeGate(clock, grace_minutes=self.params.grace_minutes))

    async def sizing(self, state) -> dict | None:
        """While it isn't ready there is no size to work out, and Alpaca isn't asked for one."""
        if not NOT_READY:
            return await super().sizing(state)
        from app.broker import account_mode
        from app.services import fund_allocation as fa
        return {"method": "fund_allocation", "editable": False, "amount": None, "budget": None,
                "applies_to_allocated_capital": False, "source": "nothing yet: it can't be switched on",
                "basis": None, "snapshot_date": None, "units": 0, "unit_label": fa.UNIT_LABEL[self.key],
                "rule": {"capital_per_unit": fa.UNIT_CAPITAL[self.key],
                         "max_units": account_mode.strategy_cap(self.key)}}

    async def risk_view(self) -> dict | None:
        """Main's view asks Alpaca for the money; until it is ready the general one will do."""
        return None if NOT_READY else await super().risk_view()

    # --- the dashboard ----------------------------------------------------------------------
    def schedule(self, day) -> list[dict]:
        return [{**x, "label": "Sell the range-edge spread"} if x["kind"] == "entry" else x
                for x in super().schedule(day)]

    async def held_state(self, day) -> dict:
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, day)
        return {**await super().held_state(day), "moved_by": _moved_by(sess)}

    async def session_today(self, today) -> dict | None:
        from app.strategies.qqq_credit_spread import store
        row = await super().session_today(today)
        return None if row is None else {**row, "moved_by": _moved_by(await store.get_session(self.key, today))}

    def daemon_status(self) -> None:
        """The outside runner was main's: nothing to look for."""
        return None

    async def status_view(self) -> dict:
        view = await super().status_view()
        view.pop("daemon")
        return view

    async def notices(self) -> list[dict]:
        """The delivered-shares banner is one for all QQQ spreads (main's)."""
        return []

    def extra_detail(self) -> dict:
        return {"price_record": price_record()}


def _moved_by(sess: dict | None) -> int | None:
    return ((sess or {}).get("data") or {}).get("moved_by")


def price_record() -> dict | None:
    """The recorded real prices compared with the backtest's (scripts/range_edge_report.py).
    None without data, or when the file can't be read."""
    from app.config import get_settings
    path = Path(get_settings().history_cache_dir) / "range_edge" / "summary.json"
    try:
        s = json.loads(path.read_text())
        gap = s["shortfall"]
        return {"days": int(s["days"]), "to": s["last_day"],
                "gap_cents": None if gap is None else round(float(gap) * 100, 2),
                "no_credit_days": int(s["no_credit_days"]),
                "not_comparable": int(s["recorded"]) - int(s["days"]) - int(s["no_credit_days"])}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("The range-edge price record can't be read (%s)", type(exc).__name__)
        return None
