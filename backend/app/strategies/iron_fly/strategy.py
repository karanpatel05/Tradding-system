"""SPY and XSP 0DTE iron flies: the registry-facing strategies. The trading logic lives
in ``runner.IronFlyRunner``; ``IronFlyStrategy`` wires it to the live feed, the Alpaca
paper executor, the 09:30 fund-snapshot sizing (floor(fund / $5,000) flies) and alerts.
The two subclasses differ only in their underlying, default params and description:
SPY is physically settled (broker-confirmed expiry), XSP is cash-settled (intrinsic at
the 4:00 pm PM settlement)."""
from __future__ import annotations

from app.strategies.base import BaseStrategy, Candidate
from app.strategies.iron_fly.executor import LiveExecutorUnavailable
from app.strategies.iron_fly.params import IronFlyParams


class IronFlyStrategy(BaseStrategy):
    """Shared code for one iron fly book. Subclasses set the key, name, universe, texts
    and ``_default_params``."""

    ready = True
    category = "Options · 0DTE iron fly"
    managed_exit = True

    def __init__(self, params: IronFlyParams | None = None) -> None:
        self._params = params

    @staticmethod
    def _default_params() -> IronFlyParams:
        raise NotImplementedError

    @property
    def params(self) -> IronFlyParams:
        return self._params or self._default_params()

    async def scan(self, universe: list[str]) -> list[Candidate]:
        return []   # fixed underlying; the runner does its own daily schedule

    def bar_interval(self) -> str:
        return "1m"

    def execution_label(self) -> str:
        return "Alpaca paper"

    # The session row (one per day, 4 leg TradeRecords) is the source of truth for
    # the Strategies screen, not a count of ledger rows.
    async def research_record(self) -> dict | None:
        from app.services.strategy_summary import session_record
        from app.strategies.iron_fly import store
        return session_record(await store.recent_sessions(self.key, 1000))

    async def session_rows(self) -> list[dict] | None:
        from app.strategies.iron_fly import store
        return await store.recent_sessions(self.key, 5000)

    async def risk_view(self) -> dict | None:
        """The fly's real risk state: its halt flag (store.halt_reason), its daily-loss
        limit (max_daily_loss_per_contract x the flies entered, or sized for today when
        not entered yet), today's booked P&L, the fund it sizes from and today's max loss."""
        from app.services import fund_allocation as fa
        from app.services.strategy_risk import own_risk
        from app.services.strategy_summary import today_et
        from app.strategies.iron_fly import store
        p = self.params
        today = today_et()
        sess = await store.get_session(self.key, today)
        pv = await fa.preview_sizing(self.key, today)
        halt = await store.halt_reason(key=self.key)
        flies = int((sess or {}).get("contracts") or 0) or pv["units"] or 0
        if sess and sess.get("realized_pnl") is not None:
            realized = sess["realized_pnl"]
        elif sess:
            # Open session: the realized part of the runner's own P&L basis
            # (logic.mark_to_market's closed legs): each leg's closed portion (stops)
            # plus unwinds and abandons (extra_pnl), less every fee booked so far.
            from app.strategies.iron_fly import logic as L
            closed = sum(L.leg_gross_pnl(leg["action"], float(leg["entry_price"]),
                                         float(leg["exit_price"]), int(leg["exit_qty"]),
                                         p.multiplier)
                         for leg in sess.get("legs") or []
                         if int(leg.get("exit_qty") or 0) and leg.get("exit_price") is not None
                         and leg.get("entry_price") is not None)
            realized = closed + float(sess.get("extra_pnl") or 0) - float(sess.get("fees") or 0)
        else:
            realized = 0.0
        open_legs = sum(1 for leg in (sess or {}).get("legs") or []
                        if int(leg.get("qty") or 0) > int(leg.get("exit_qty") or 0))
        return own_risk(
            equity=pv["amount"], equity_source="daily fund snapshot (Alpaca net liquidation "
            "x allocation %)", equity_basis=pv["basis"],
            halted=bool(halt), halt_reason=halt, realized_today=realized,
            daily_loss_limit=-p.max_daily_loss_per_contract * flies if flies else None,
            daily_loss_rule=(f"${p.max_daily_loss_per_contract:,.0f} per fly x "
                             f"{flies or 'the flies entered'} "
                             f"({'entered today' if sess and sess.get('contracts') else 'sized today'});"
                             " a breach halts new entries until cleared"),
            max_risk=(sess or {}).get("max_loss"),
            max_risk_rule="today's iron fly max loss at entry (wing width minus credit, x flies)",
            open_positions=open_legs,
            session_status=(sess or {}).get("status"),
            daily_loss_breached=bool((sess or {}).get("daily_loss_breached")))

    async def booked_fees(self, day) -> float | None:
        """The session's ``fees`` (fees_per_contract x every filled contract)."""
        from app.strategies.iron_fly import store
        sess = await store.get_session(self.key, day)
        return float(sess.get("fees") or 0.0) if sess else None

    async def entry_credit(self, today) -> dict | None:
        """Today's filled entry: the combo's booked net credit per fly (from the leg fill
        prices) x the flies filled. None before the fill or when there was no entry."""
        from app.strategies.iron_fly import store
        sess = await store.get_session(self.key, today)
        if not sess or not sess.get("entry_time") or not sess.get("net_credit"):
            return None
        return {"per_unit": sess["net_credit"], "quantity": sess.get("contracts") or 0,
                "multiplier": self.params.multiplier}

    async def session_pnl_today(self, today) -> float | None:
        """Today's session realized_pnl (exact: includes unwind P&L and fees that no
        TradeRecord carries). While the fly is still open it is not set yet, and the
        router falls back to the legs already closed today."""
        from app.strategies.iron_fly import store
        sess = await store.get_session(self.key, today)
        if sess and sess.get("realized_pnl") is not None:
            return round(sess["realized_pnl"], 2)
        return None

    async def session_today(self, today) -> dict | None:
        from app.strategies.iron_fly import store
        sess = await store.get_session(self.key, today)
        return ({"status": sess["status"], "reason": sess.get("reason"),
                 "realized_pnl": sess.get("realized_pnl")} if sess else None)

    def schedule(self, day) -> list[dict]:
        from datetime import datetime, timedelta

        from app.services.market import regular_session_close
        from app.services.strategy_summary import ET
        p = self.params
        close = regular_session_close(day)
        if close is None:
            return []
        entry = datetime.combine(day, p.entry_time, ET)
        events = [{"kind": "entry", "label": "Sell the at-the-money iron fly", "at": entry.isoformat(),
                   "skipped": (close - entry).total_seconds() / 60 < p.min_minutes_to_close}]
        if p.close_before_settlement:
            flatten = close - timedelta(minutes=p.flatten_minutes_before_close)
            events.append({"kind": "exit", "label": "Flatten before settlement", "at": flatten.isoformat()})
        else:
            events.append({"kind": "exit", "label": "Hold to expiration", "at": close.isoformat()})
        return events

    async def has_unfinished_session(self) -> bool:
        from app.strategies.iron_fly import store
        return await store.has_unfinished(self.key)

    async def sizing(self, state) -> dict | None:
        """Read-only: today's fund snapshot (or a live preview when none exists yet) and
        the flies it sizes before the max-loss and buying-power checks. Never creates a
        snapshot."""
        from app.services import fund_allocation as fa
        from app.services.strategy_summary import today_et
        pv = await fa.preview_sizing(self.key, today_et())
        out = {"method": "fund_allocation", "editable": False,
               "amount": pv["amount"], "budget": None,
               "applies_to_allocated_capital": False,
               "source": "daily fund snapshot (Alpaca net liquidation x allocation %)",
               "basis": pv["basis"], "snapshot_date": pv["snapshot_date"],
               "units": pv["units"], "unit_label": pv["unit_label"],
               "rule": {"capital_per_unit": fa.UNIT_CAPITAL[self.key],
                        "checks": "before the max-loss and buying-power checks"}}
        if pv["amount"] is not None:
            out.update(percent=pv["percent"], equity=pv["equity"])
        return out

    def activation_block_reason(self) -> str | None:
        p = self.params
        errs = p.validate()
        if errs:
            return f"Invalid {p.ticker} fly settings: {'; '.join(errs)}."
        if p.mode == "alpaca_paper":
            from app.strategies.iron_fly.alpaca_executor import AlpacaPort
            why = AlpacaPort(self.key).routing_block()
            return (f"{p.ticker} trades on Alpaca paper and can't place orders: {why}."
                    if why else None)
        if p.mode != "alpaca_paper":
            return (f"Live mode is refused: {LiveExecutorUnavailable.REASON}. "
                    "Set XSP_FLY_MODE=alpaca_paper (the fly's settings keep their original env names).")
        return None

    def resume_block_reason(self) -> str | None:
        """A fly worker that was on always resumes at boot unless its settings are
        invalid: a refusal (routing off, keys missing) must never strand an open fly.
        Its orders still go through the gated path, so nothing is sent while routing
        is off; a rejected stop close alerts."""
        errs = self.params.validate()
        return f"Invalid {self.params.ticker} fly settings: {'; '.join(errs)}." if errs else None

    def build_runner(self):
        from app.services.alerts import send_alert
        from app.strategies.iron_fly.feed import TastytradeFeed
        from app.strategies.iron_fly.runner import IronFlyRunner, RealClock

        p = self.params
        feed = TastytradeFeed()
        clock = RealClock()
        if p.mode == "alpaca_paper":
            from app.strategies.iron_fly.alpaca_executor import (AlpacaFlyExecutor,
                                                                     AlpacaPort)
            executor = AlpacaFlyExecutor(AlpacaPort(self.key), feed, clock)
        else:
            executor = LiveExecutorUnavailable()
        from app.services import fund_allocation
        return IronFlyRunner(self.key, p, feed, executor, clock,
                             equity_fn=self._equity, alert_fn=send_alert,
                             entries_paused_fn=self._entries_paused,
                             fund_fn=lambda d: fund_allocation.fund_sizing(self.key, d))

    async def run_live(self) -> None:
        """Engine entry point (dispatched first by ``engine.worker.run_strategy``)."""
        await self.build_runner().run_forever()
        await self._finish_pause()

    async def _entries_paused(self) -> bool:
        from app.db.base import session_scope
        from app.db.models import StrategyState
        async with session_scope() as session:
            state = await session.get(StrategyState, self.key)
            return state is None or state.status in ("stopped", "exiting")

    async def manage_existing(self) -> None:
        """Finish previously opened legs, then leave the strategy stopped."""
        await self.build_runner().run_forever(manage_only=True)
        await self._finish_pause()

    async def _finish_pause(self) -> None:
        from sqlalchemy import update
        from app.db.base import session_scope
        from app.db.models import StrategyState

        async with session_scope() as session:
            await session.execute(update(StrategyState).where(
                StrategyState.key == self.key, StrategyState.status == "exiting"
            ).values(status="stopped"))

    async def _equity(self) -> float:
        """Sizing equity: starting equity + every finished session's realized P&L
        (net of fees). Sessions with an unknown result (kill switch) count as 0."""
        from app.strategies.iron_fly import store
        return self.params.starting_equity + await store.realized_total(self.key)

    async def status_view(self) -> dict:
        from app.strategies.iron_fly import store
        recent = await store.recent_sessions(self.key, 10)

        def live_ids(s: dict) -> list[int]:
            return [l["trade_id"] for l in s.get("legs") or []
                    if l.get("trade_id") and l.get("status") in ("open", "stopping")]

        # The kill switch closes the leg TradeRecords but the runner only marks the
        # session killed on its next start; show it as killed meanwhile.
        states = await store.trade_states(
            [i for s in recent if s.get("status") == "open" for i in live_ids(s)])

        def view(s: dict) -> dict:
            out = {k: v for k, v in s.items() if k != "fills"}
            for k, v in out.items():
                if hasattr(v, "isoformat"):
                    out[k] = v.isoformat()
            out["fill_count"] = len(s.get("fills") or [])
            ids = live_ids(s) if s.get("status") == "open" else []
            if ids and all(states.get(i, {}).get("status") == "closed" for i in ids):
                out["status"] = "killed"
                out["reason"] = "legs closed by the kill switch; exit prices unknown"
            return out

        return {"mode": self.params.mode, "halt": await store.halt_reason(key=self.key),
                "equity": round(await self._equity(), 2),
                "starting_equity": self.params.starting_equity,
                "capital_per_fly": self.params.capital_per_fly,
                "sessions": [view(s) for s in recent]}


class SpyIronFlyStrategy(IronFlyStrategy):
    """Archived: XSP (cash-settled) replaced it. Kept for its history and backtest reports,
    and to finish sessions opened before the switch (broker-confirmed expiry, delivered
    shares). It never opens a new SPY fly."""

    archived = True
    key = "spy_iron_fly"
    name = "SPY 0DTE Iron Fly (archived)"
    universe = ("SPY",)
    description = ("Historical SPY iron fly sessions and replays. New iron fly entries use "
                   "XSP (cash-settled). Sold a same-day iron fly on SPY at 09:45 ET with a "
                   "separate stop on each short option and held surviving contracts to "
                   "expiration on Alpaca paper.")
    rules = [
        "Once per trading day, select the standard 100-share SPY options expiring that day.",
        "Sell the nearest listed at-the-money call and put, and buy wings nearest 10 points away.",
        "Enter all four legs as one net-credit limit order. Skip when prices, spread or risk checks fail.",
        "Each short's stop is 1.5× its entry fill. Right after entry, Alpaca holds a buy-to-close "
        "stop-limit for it: trigger $0.10 below the stop, limit at the stop plus max($0.30, 10%).",
        "If the stop is skipped (the ask at or over it on a clean, confirmed quote and the Alpaca "
        "stop unfilled), cancel that stop and buy back with a market order. On a stubby quote, "
        "pause the Alpaca stop and use the app's capped limit instead.",
        "Hold remaining contracts through the session close. Confirm expiration, exercise and "
        "assignment against Alpaca's records and track resulting SPY shares separately.",
        "Size floor(fund / $5,000) flies from the 09:30 fund snapshot, subject to buying power, the per-fly loss limit and the daily-loss limit.",
    ]
    entry_logic = "09:45 ET: sell the at-the-money SPY iron fly with 10-point wings."
    exit_logic = ("Manage each short's 1.5× stop through the regular or shortened session close. "
                  "Hold remaining legs to expiration and reconcile any share delivery with Alpaca.")
    selection_criteria = "SPY ETF options expiring today, standard 100-share deliverable."
    backtest_note = ("The daily SPY backtest values surviving legs at expiration and shows Alpaca "
                     "commissions and estimated fees. The archived option-print replay models pre-expiry closes.")

    @staticmethod
    def _default_params() -> IronFlyParams:
        return IronFlyParams.for_spy()

    ARCHIVED_REASON = "SPY is archived. The iron fly trades XSP."

    def activation_block_reason(self) -> str:
        return self.ARCHIVED_REASON

    async def run_live(self) -> None:
        """Archived: only finish existing sessions, never enter."""
        await self.manage_existing()

    async def _entries_paused(self) -> bool:
        return True          # belt and braces: the runner can never open a SPY fly


class XspIronFlyStrategy(IronFlyStrategy):
    """XSP (Mini-SPX): cash-settled, European, PM-settled. No assignment or share delivery,
    so surviving legs settle at intrinsic against the 4:00 pm settlement value."""

    key = "xsp_iron_fly"
    name = "XSP 0DTE Iron Fly"
    universe = ("XSP",)
    description = ("Sells a same-day iron fly on XSP (Mini-SPX: cash-settled, European) at "
                   "09:45 ET with a separate stop on each short option. Holds surviving "
                   "contracts to the 4:00 pm cash settlement on Alpaca paper; no assignment "
                   "or share delivery.")
    rules = [
        "Once per trading day, select the PM-settled XSP options expiring that day "
        "(skip the day if none is listed).",
        "Sell the nearest listed at-the-money call and put, and buy wings nearest 10 points away.",
        "Enter all four legs as one net-credit limit order at the exact fresh mid credit "
        "(rounded up to the cent), re-read every second and re-sent only when the mid moves "
        "a cent, until every sized fly fills or 15:00 ET. No price concession and no re-cut: "
        "the quantity stays as sized at 09:45. Every order is a complete iron fly; flies "
        "that fill early get their stop levels and Alpaca stop-limits at once (re-sized as "
        "more fill), and a stop touch, the daily-loss limit or stale quotes on them ends "
        "the chase. Skip the day if nothing fills by 15:00, or when prices, spread or risk "
        "checks fail.",
        "If the entry fills unpaired, the missing legs are bought or sold at the fresh mid "
        "(5 tries), then at the takeable price for up to 60 seconds; still unpaired, the "
        "excess is unwound and the strategy halts with an alert.",
        "Each short's stop is 1.5× its entry fill, on the ask. Right after entry, Alpaca holds "
        "a buy-to-close stop-limit for it on XSP's price step: trigger about $0.10 below the "
        "stop, limit at the stop plus max($0.30, 10%), never above that cap.",
        "When the app's own stop fires (the ask at or over the stop on a fresh, two-sided, "
        "sane quote), it cancels the Alpaca stop and buys back at the fresh mid (to the cent; "
        "to the next nickel at or above $3.00), re-read every second until filled, no price "
        "cap, never a market order. On a stubby quote near the trigger the Alpaca stop is "
        "paused. Wings are never stopped. Kill switch and flattens stay immediate.",
        "Hold remaining contracts to the 4:00 pm PM cash settlement, booked at intrinsic "
        "against the XSP settlement value. XSP is cash-settled: no assignment or delivery risk.",
        "Size floor(fund / $5,000) flies from the 09:30 fund snapshot, subject to buying power, "
        "the per-fly loss limit and the daily-loss limit.",
    ]
    entry_logic = "09:45 ET: sell the at-the-money XSP iron fly with 10-point wings."
    exit_logic = ("Manage each short's 1.5× stop through the regular or shortened session close. "
                  "Hold remaining legs to the 4:00 pm cash settlement at intrinsic.")
    selection_criteria = "XSP index options expiring today, PM-settled (cash, European)."
    backtest_note = ("No in-app XSP backtest (no historical XSP option quotes here). Validate "
                     "with the Alpaca paper sessions (GET /api/strategies/xsp_iron_fly/sessions).")

    @staticmethod
    def _default_params() -> IronFlyParams:
        return IronFlyParams.for_xsp()
