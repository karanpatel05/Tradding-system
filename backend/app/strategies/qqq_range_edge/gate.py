"""Range-edge's entry gate (ADR-0032): it reads the facts, asks ``entry_rules`` and answers the
runner's four questions (``qqq_credit_spread.entry_gate``). It sends nothing and saves nothing.

It never raises, and answers within ``LIMIT`` seconds: what it can't read, or not in time, is
"wait" with the reason. "Go" always rests on facts read for that question. Only a "wait" that
came from Alpaca is repeated for ``ALPACA_REST`` seconds without asking Alpaca again."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from datetime import date, datetime, timedelta

from app.qqq_keys import QQQ_KEYS
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.entry_gate import GO, NO, WAIT, Chosen, Own, Said
from app.strategies.qqq_range_edge import entry_rules as rules

logger = logging.getLogger("trading.qqq_range_edge.gate")

MAIN, XSP = QQQ_KEYS[0], "xsp_iron_fly"
AFTER_ENTRY = timedelta(minutes=1)      # range-edge's own start: main's 10:30 plus this
LIMIT = 3.0                             # seconds for one answer
ALPACA_REST = 5.0
# What main's first hour can lack and still get; anything else it says is final for the day.
_BARS_MAY_COME = ("incomplete_first_hour", "missing_first_or_last_hour_minute", "invalid_first_hour")


class Facts:
    """Everything the gate reads. None: it isn't there; a failed read raises."""

    MOST_ORDERS = 500                   # Alpaca's largest page

    async def main_day(self, day: date) -> dict | None:
        from app.strategies.qqq_credit_spread import store
        return await store.get_session(MAIN, day)

    def main_running(self) -> bool:
        from app.engine.manager import engine_manager
        return engine_manager.is_running(MAIN)

    async def main_paused(self) -> bool:
        """It takes no new entry, by the states main itself asks for (``_entries_paused``)."""
        from app.db.base import session_scope
        from app.db.models import StrategyState
        async with session_scope() as s:
            row = await s.get(StrategyState, MAIN)
            return row is not None and row.status in ("stopped", "exiting")

    async def xsp_status(self, day: date) -> str | None:
        from app.strategies.iron_fly import store
        row = await store.get_session(XSP, day)
        return row["status"] if row else None

    async def buying_power(self) -> float | None:
        from app.broker.alpaca_client import request
        value = ((await request("GET", "/v2/account")) or {}).get("options_buying_power")
        return None if value is None else float(value)

    async def open_orders(self) -> list[dict]:
        return await self._rows("/v2/orders", status="open", nested="true", limit=self.MOST_ORDERS)

    async def positions(self) -> dict[str, dict]:
        from app.broker.ledger import occ_unpadded
        return {occ_unpadded(p.get("symbol") or ""): {"qty": self._signed(p)}
                for p in await self._rows("/v2/positions")}

    @staticmethod
    def _signed(position: dict) -> int:
        n = int(float(position["qty"]))
        return -abs(n) if position.get("side") == "short" else n

    async def _rows(self, path: str, **params) -> list[dict]:
        """A list from Alpaca. An empty reply isn't an empty list, and a full page isn't all."""
        from app.broker.alpaca_client import request
        rows = await request("GET", path, params=params or None)
        if not isinstance(rows, list) or len(rows) >= self.MOST_ORDERS:
            raise ValueError(f"{path} can't be read in full")
        return rows

    async def both_limit(self) -> tuple[bool, int | None]:
        """(could it be read, the most spreads of both strategies together). None: no limit,
        which only paper has. Never saved, it follows main's cap."""
        from app.broker import account_mode
        from app.qqq_keys import QQQ_BOTH
        from app.services import strategy_caps
        rows = await strategy_caps.refresh()
        if rows is None and account_mode.is_live():
            return False, None
        saved = strategy_caps.in_force(QQQ_BOTH, rows)
        return True, strategy_caps.in_force(MAIN, rows) if saved is None else saved




class RangeEdgeGate:
    def __init__(self, clock, facts: Facts | None = None, grace_minutes: int = 10) -> None:
        """``grace_minutes``: main's, how long after 10:30 it may still begin its day."""
        self.clock, self.facts, self.grace = clock, facts or Facts(), timedelta(minutes=grace_minutes)
        self._bars: tuple[date, asyncio.Task] | None = None
        self._left: set[asyncio.Task] = set()           # reads nobody waits for any more
        self._rest: dict[tuple, tuple[float, Said]] = {}

    # --- the four questions ---------------------------------------------------------------
    async def signal(self, plan: L.SessionPlan, bars: Callable[[], Awaitable[list[dict]]]) -> Chosen:
        async def ask(until: float) -> Chosen:
            main, xsp = await self._day(plan)
            own = None
            if not main.data.get("signal") and (main.status in rules.NOT_SENT
                                                or main.never_starts(self.clock.now())):
                own, why = await self._mains_signal(plan, bars, until)
                if own is None:
                    return Chosen(why)
            pick = rules.strikes(plan.day, self.clock.now(), main, own and own.to_dict())
            if not pick.answer.go:
                return Chosen(await self._if_paused(main, _said(pick.answer)))
            turn = self._turn(plan, main, xsp)
            if not turn.go:
                return Chosen(_said(turn))
            base = own if pick.own else L.Signal.from_dict(dict(main.data["signal"]))
            short, long = pick.strikes.short, pick.strikes.long
            signal = replace(base, short_strike=short, long_strike=long,
                             short_symbol=L.occ_symbol(plan.day, pick.right, short, base.ticker),
                             long_symbol=L.occ_symbol(plan.day, pick.right, long, base.ticker))
            told = pick.answer.reason
            if pick.strikes.moved:
                told += f" ({pick.strikes.moved} further out, clear of the main spread)"
            if pick.own:
                told += "; the main spread has no strikes today, so its rule was worked out here"
            return Chosen(Said(GO, told), signal, pick.strikes.moved)
        return await self._answer("the main spread's day", ask, Chosen)

    async def room(self, plan: L.SessionPlan, qty: int) -> tuple[int | None, str]:
        async def ask(_until: float) -> tuple[int | None, str]:
            known, limit = await self.facts.both_limit()
            if not known:
                return None, "the limit for both QQQ spreads can't be read"
            if limit is None:
                return qty, "no limit for both QQQ spreads"
            main, _ = await self._day(plan, xsp=False)
            used = 0
            if main.status not in rules.NOT_SENT and not main.never_starts(self.clock.now()):
                used = rules.spread_count(main.data.get("sized_qty"))
                if used is None:
                    return None, "the main spread's size isn't known yet"
            left = max(0, limit - used)
            return min(qty, left), (f"the limit for both QQQ spreads is {limit}, "
                                    f"the main spread uses {used}")
        return await self._answer("the limit for both QQQ spreads", ask,
                                  lambda said: (None, said.reason))

    async def may_send(self, plan: L.SessionPlan, signal: L.Signal, qty: int, own: Own) -> Said:
        async def ask(_until: float) -> Said:
            main, xsp = await self._day(plan)
            turn = self._turn(plan, main, xsp)
            if not turn.go:
                return _said(turn)

            async def alpaca() -> Said:
                async def account() -> tuple[list[dict], dict[str, dict]]:
                    # Orders first: one that fills between the two then shows in at least one.
                    return await self.facts.open_orders(), await self.facts.positions()
                # The money beside them: three slow answers in a row would never fit the limit.
                power, (orders, positions) = await asyncio.gather(self.facts.buying_power(), account())
                enough = rules.money(power, qty, main.unfilled(self.clock.now()))
                if not enough.go:
                    return _said(enough)
                return _said(rules.account((signal.short_symbol, signal.long_symbol), positions,
                                           orders, own.order_ids, own.held))
            return await self._rested(("send", plan.day, qty, own.order_ids, tuple(sorted(own.held.items()))),
                                      alpaca)
        return await self._answer("the account", ask, lambda said: said)

    async def may_replace(self, plan: L.SessionPlan, signal: L.Signal, remaining: int,
                          more: float) -> Said:
        async def ask(_until: float) -> Said:
            main, _ = await self._day(plan, xsp=False)
            now = self.clock.now()
            if main.finished(now):
                return Said(GO, "the main spread's entry is over")

            async def alpaca() -> Said:
                return _said(rules.money_to_replace(await self.facts.buying_power(), more,
                                                    main.unfilled(now)))
            return await self._rested(("replace", plan.day, remaining, more), alpaca)
        return await self._answer("the account", ask, lambda said: said)

    async def _if_paused(self, main: rules.Main, said: Said) -> Said:
        """While main hasn't begun its entry, say so when that is because it is paused. Still a
        "wait": it can be started again. Only the words change, so a failed read changes nothing."""
        if main.status not in (None, "pending"):
            return said
        try:
            paused = await self.facts.main_paused()
        except Exception:  # noqa: BLE001
            return said
        if not paused:
            return said
        return replace(said, reason="the main spread is paused before its entry, and could still be "
                                    "started again")

    # --- the facts ------------------------------------------------------------------------
    async def _day(self, plan: L.SessionPlan, xsp: bool = True) -> tuple[rules.Main, str | None]:
        # Whether it runs first: a worker that starts in between then counts as off with a day.
        running = self.facts.main_running()
        row, fly = await asyncio.gather(self.facts.main_day(plan.day),
                                        self.facts.xsp_status(plan.day) if xsp else _nothing())
        return rules.Main(row["status"] if row else None, (row or {}).get("data") or {}, running,
                          plan.entry + self.grace), fly

    def _turn(self, plan: L.SessionPlan, main: rules.Main, xsp: str | None) -> rules.Answer:
        return rules.may_start(self.clock.now(), main, start=plan.entry + AFTER_ENTRY, xsp=xsp)

    async def _mains_signal(self, plan, bars, until: float) -> tuple[L.Signal | None, Said]:
        """Main's signal, worked out here from the first hour. The bars come over the shared price
        connection and can take longer than one answer may, so their read goes on by itself."""
        if self._bars is None or self._bars[0] != plan.day:
            self._bars = plan.day, asyncio.ensure_future(bars())
        task = self._bars[1]
        await asyncio.wait({task}, timeout=max(0.0, until - time.monotonic()))
        if not task.done():
            return None, Said(WAIT, "the first hour's prices are still being read")
        self._bars = None
        if task.cancelled() or task.exception() is not None:
            return None, Said(WAIT, "the first hour's prices can't be read")
        signal, why = L.first_hour_signal(task.result() or [], plan)
        if signal is not None:
            return signal, Said(GO, "")
        if why in _BARS_MAY_COME:
            return None, Said(WAIT, f"the first hour's prices aren't complete ({why})")
        return None, Said(NO, "no trade today: the first hour ended at the price it began at"
                          if why == "flat_first_hour" else f"no trade today by the main spread's rule ({why})")

    async def _rested(self, question: tuple, ask: Callable[[], Awaitable[Said]]) -> Said:
        """A "wait" that came from Alpaca holds for a few seconds; anything else is asked anew."""
        at, said = self._rest.get(question, (0.0, None))
        if said is not None and time.monotonic() - at < ALPACA_REST:
            return said
        self._rest.clear()
        try:
            said = await ask()
        except Exception as exc:  # noqa: BLE001 - Alpaca didn't answer: don't ask again at once
            logger.warning("range-edge: Alpaca can't be read before the entry (%s)", exc)
            said = Said(WAIT, "the Alpaca account can't be read", alert=True)
        if said.decision == WAIT:
            self._rest[question] = time.monotonic(), said
        return said

    async def _answer(self, what: str, ask: Callable[[float], Coroutine], wait: Callable):
        """``ask`` within the limit; else what ``wait`` makes of a "wait". A late read is left to
        finish by itself: it changes nothing."""
        task = asyncio.ensure_future(ask(time.monotonic() + LIMIT - 0.2))
        self._left.add(task)
        task.add_done_callback(self._finished)
        await asyncio.wait({task}, timeout=LIMIT)
        if not task.done():
            return wait(Said(WAIT, f"{what} can't be read in time", alert=True))
        if task.cancelled() or task.exception() is not None:
            return wait(Said(WAIT, f"{what} can't be read", alert=True))
        return task.result()

    def _finished(self, task: asyncio.Task) -> None:
        self._left.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.warning("range-edge: a check before the entry failed", exc_info=exc)


async def _nothing() -> None:
    return None


def _said(answer: rules.Answer) -> Said:
    return Said(answer.decision, answer.reason, answer.alert)
