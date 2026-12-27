"""The XSP 0DTE iron fly: the registry-facing strategy. The trading logic lives in
``runner.IronFlyRunner``; ``IronFlyStrategy`` wires it to the live feed, the Alpaca paper
executor, the 09:30 fund-snapshot sizing (floor(fund / $3,000) flies, 1 below $3,000) and alerts.
``XspIronFlyStrategy`` sets the underlying, default params and description. XSP is
cash-settled: surviving legs settle at intrinsic against the 4:00 pm PM settlement value.
(The archived SPY iron fly was removed under ADR-0013; its session rows stay in the DB.)"""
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
        from app.broker.account_mode import account_label
        return account_label()

    # The session row (one per day, 4 leg TradeRecords) is the source of truth for
    # the Strategies screen, not a count of ledger rows.
    async def research_record(self) -> dict | None:
        from app.services.strategy_summary import session_record
        from app.services.unpriced import unpriced_days
        from app.strategies.iron_fly import store
        return session_record(await store.recent_sessions(self.key, 1000),
                              await unpriced_days(self.key))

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
            events.append({"kind": "exit", "label": "Flatten before settlement", "at": flatten.isoformat(),
                           "hold_to_expiry": False})
        else:
            events.append({"kind": "exit", "label": "Hold to expiration", "at": close.isoformat(),
                           "hold_to_expiry": True})
        return events

    # --- chart overlay (ADR-0028; BACKEND's #221 hooks) ----------------------------
    _CHART_NONE = ("waiting", "skipped", "missed", "failed")
    _CHART_SETTLED = ("settled", "closed", "killed")

    async def chart_session(self, today) -> dict | None:
        """Today's fly for the XSP chart, or None with no position (the usual case at
        cap 0: no row, a 09:45 wait, a skip, a miss, or an entry that never filled).
        state (ARCHITECT's final contract, ADR-0028): "open" from the first fill until
        the session close; "expiring" from the close until the cash settlement books
        (read at close + 60 s; the router marks pnl provisional); "settled" once every
        leg is closed by stops or the settlement. An error/mode-mismatch row follows its
        legs. No P&L here (live_positions)."""
        from app.strategies.iron_fly import store
        s = await store.get_session(self.key, today)
        if not s or s.get("status") in self._CHART_NONE:
            return None
        legs = [l for l in s.get("legs") or [] if int(l.get("qty") or 0) > 0]
        if not legs:
            return None                                   # entering, nothing filled
        status = s.get("status")
        if status in self._CHART_SETTLED:
            state = "settled"
        elif status in ("open", "entering"):
            state = "open"
        else:                                             # error, mode_mismatch, ...
            still = any(int(l["qty"]) > int(l.get("exit_qty") or 0) for l in legs)
            state = "open" if still else "settled"
        close = s.get("close_time")
        if state == "open" and close is not None and _chart_now() >= close:
            state = "expiring"
        return {"state": state, "entry_time": s.get("entry_time"), "status": status,
                "close_time": close,
                "body_strike": s.get("body_strike"), "net_credit": s.get("net_credit"),
                "legs": [{"role": l["role"], "strike": float(l["strike"]),
                          "qty": int(l["qty"]), "exit_qty": int(l.get("exit_qty") or 0)}
                         for l in legs]}

    async def chart_overlay(self, session: dict) -> list[dict]:
        """XSP-scale price lines: the body, both wings and the two breakevens."""
        if not session:
            return []
        lines = []
        body = session.get("body_strike")
        if body is not None:
            lines.append({"price": float(body), "kind": "body", "label": f"Body {float(body):g}"})
        for l in session.get("legs") or []:
            if l["role"] == "long_call":
                lines.append({"price": l["strike"], "kind": "wing",
                              "label": f"Call wing {l['strike']:g}"})
            elif l["role"] == "long_put":
                lines.append({"price": l["strike"], "kind": "wing",
                              "label": f"Put wing {l['strike']:g}"})
        lo_hi = self.chart_breakevens(session)
        for px, side in zip(lo_hi, ("Lower", "Upper")):
            lines.append({"price": px, "kind": "breakeven", "label": f"{side} breakeven {px:.2f}"})
        return lines

    def chart_breakevens(self, session: dict | None) -> list[float]:
        """ADR-0028 chart overlay hook (XSP only): the fly's two expiry breakevens on
        the XSP scale, body - net credit and body + net credit (net credit per share,
        set when the fly opened). [] when there is no opened fly to draw (no session,
        a wait or skip, or an entry not yet filled). BACKEND draws the strike lines and
        takes the P&L from live_positions; this adds no P&L of its own."""
        if not session:
            return []
        body, credit = session.get("body_strike"), session.get("net_credit")
        try:
            body, credit = float(body), float(credit)
        except (TypeError, ValueError):
            return []
        if credit <= 0:
            return []
        return [round(body - credit, 4), round(body + credit, 4)]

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
                        "max_units": pv.get("max_units"),     # the live cap; None = uncapped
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
            from app.broker.account_mode import account_label
            return (f"{p.ticker} trades on {account_label()} and can't place orders: {why}."
                    if why else None)
        if p.mode != "alpaca_paper":
            return (f"Live mode is refused: {LiveExecutorUnavailable.REASON}. "
                    "Set XSP_FLY_MODE=alpaca_paper (the fly's settings keep their original env names).")
        return None

    def resume_block_reason(self) -> str | None:
        """A fly worker that was on always resumes at boot: a refusal (keys missing, bad
        settings) must never strand an open fly. ``IronFlyParams.for_xsp`` always gives usable
        settings, so only hand-made params can be refused here.
        Its orders still go through the gated path; a rejected stop close alerts."""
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

    async def end_entry_wait(self, reason: str) -> list:
        """Called by Pause/Stop and the kill switch after the worker is cancelled: a
        09:45 entry wait (no order sent) is closed as skipped, never resumed later."""
        from app.strategies.iron_fly import store
        return await store.close_waiting(self.key, reason)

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

        from app.broker import account_mode
        try:
            sizing = await self.sizing(None)
        except Exception:  # noqa: BLE001 - a status read never fails on the preview
            sizing = None
        # "mode" is the executor kind ("alpaca_paper" = the Alpaca executor, on whichever
        # account): "account" says which account the app runs on. Live sizing is the
        # daily fund snapshot ("sizing"); "equity" / "starting_equity" are the legacy
        # equity path (starting_equity + realized P&L), which only sizes a runner built
        # without a fund snapshot (never the live strategy), shown for reference.
        return {"mode": self.params.mode, "account": account_mode.mode(),
                "account_label": account_mode.account_label(),
                "halt": await store.halt_reason(key=self.key),
                "sizing": sizing,
                "equity": round(await self._equity(), 2),
                "starting_equity": self.params.starting_equity,
                "equity_basis": "legacy: not used for sizing (live sizes from the daily "
                                "fund snapshot, see sizing)",
                "capital_per_fly": self.params.capital_per_fly,
                "sessions": [view(s) for s in recent]}


class XspIronFlyStrategy(IronFlyStrategy):
    """XSP (Mini-SPX): cash-settled, European, PM-settled. No assignment or share delivery,
    so surviving legs settle at intrinsic against the 4:00 pm settlement value."""

    key = "xsp_iron_fly"
    name = "XSP 0DTE Iron Fly"
    chart_symbols = ("XSP",)          # the chart overlay (ADR-0028)
    universe = ("XSP",)
    _description = ("Sells a same-day iron fly on XSP (Mini-SPX: cash-settled, European) at "
                   "09:45 ET with a separate stop on each short option. Holds surviving "
                   "contracts to the cash settlement at the close (4:00 pm; 1:00 pm on a half "
                   "day) on Alpaca paper; no assignment "
                   "or share delivery.")
    rules = [
        "Once per trading day, select the PM-settled XSP options expiring that day "
        "(skip the day if none is listed).",
        "Sell the nearest listed at-the-money call and put, and buy wings nearest 10 points away.",
        "Enter all four legs as one net-credit limit order at the fresh natural credit "
        "(short bids minus wing asks, rounded down to the cent; no floor), re-read every "
        "second and re-sent only when it moves a cent, until every sized fly fills or the "
        "entry cutoff: 15:00 ET, or 30 minutes before an earlier close (12:30 on a half "
        "day). A natural more than $0.20 below the mid (a stub) is never sent: the resting "
        "order is left as is until the book is clean. Bad data or a stub at 09:45 is "
        "waited out (re-checked every second, no order) up to the cutoff, never skipped. "
        "The quantity stays as sized. Every order is a complete iron fly; flies that fill "
        "early get their stop levels and Alpaca stop-limits at once (re-sized as more "
        "fill), and a stop touch, the daily-loss limit or stale quotes on them ends the "
        "chase. Nothing filled by the cutoff ends the day unfilled; halts, an unreadable "
        "fund snapshot, sizing or risk checks skip it.",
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
        "Hold remaining contracts to the PM cash settlement at the close (4:00 pm; 1:00 pm "
        "on a half day), booked at intrinsic "
        "against the XSP settlement value. XSP is cash-settled: no assignment or delivery risk.",
        "Size floor(fund / $3,000) flies from the 09:30 fund snapshot (1 fly when the fund is "
        "below $3,000), subject to buying power, "
        "the per-fly loss limit and the daily-loss limit.",
    ]
    entry_logic = "09:45 ET: sell the at-the-money XSP iron fly with 10-point wings."
    exit_logic = ("Manage each short's 1.5× stop through the regular or shortened session close. "
                  "Hold remaining legs to the cash settlement at the close (4:00 pm, or "
                  "1:00 pm on a half day) at intrinsic.")
    selection_criteria = "XSP index options expiring today, PM-settled (cash, European)."
    _backtest_note = ("No in-app XSP backtest (no historical XSP option quotes here). Validate "
                     "with the Alpaca paper sessions (GET /api/strategies/xsp_iron_fly/sessions).")

    @property
    def description(self) -> str:
        from app.broker.account_mode import live_text
        return live_text(self._description)

    @property
    def backtest_note(self) -> str:
        from app.broker.account_mode import live_text
        return live_text(self._backtest_note)

    @staticmethod
    def _default_params() -> IronFlyParams:
        return IronFlyParams.for_xsp()


def _chart_now():
    """Now (aware UTC), for the chart's open -> expiring switch at the session close."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)
