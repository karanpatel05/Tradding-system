"""QQQ first-hour ATM credit spread, run IN-APP on the Alpaca PAPER account.

The trading logic is a port of the external runner (``~/live_system_maintenance/live``,
``com.karan.spreadlive``) checked for parity against its own functions; orders go only
to Alpaca paper through the app's tagged, paper-locked path, and Tastytrade supplies
market data only. Unlike the runner, there is no 15:30 model exit: every spread is
held to the 15:50 flat close. See ``runner.QqqSpreadRunner`` for the day's timeline.

The external daemon may keep trading real money on Tastytrade, but its own Alpaca paper
copy (``--alpaca-paper``) shares this account and closes by the positions Alpaca reports,
so activation is refused while that copy is on. Nothing here writes the daemon's
files or touches its LaunchAgent; its lock and process line are only READ.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from pathlib import Path

from app.strategies.base import BaseStrategy, Candidate
from app.strategies.qqq_credit_spread.params import QqqSpreadParams

logger = logging.getLogger("trading.qqq_spread")



# pid -> (monotonic time read, command line); see _process_command.
_PS_CACHE: dict[int, tuple[float, str]] = {}
_PS_CACHE_SECONDS = 30.0
_monotonic = time.monotonic          # test hook for the cache clock


class QqqCreditSpreadStrategy(BaseStrategy):
    key = "qqq_credit_spread"
    name = "QQQ First-Hour Credit Spread"
    chart_symbols = ("QQQ",)          # the chart overlay (ADR-0028)
    ready = True
    # Pause/Stop with a session in flight keeps the worker managing it to the close
    # (status "exiting"), like the XSP fly (the user, 2026-12-16: "Manage until close").
    managed_exit = True
    category = "Options · 0DTE credit spread"
    universe = ("QQQ",)

    async def chart_session(self, today) -> dict | None:
        """ADR-0028: today's row mapped to open / expiring / settled (None: no position),
        from the plan's close (13:00 on a half day); see chart.session_state."""
        from datetime import datetime

        from app.strategies.qqq_credit_spread import chart
        from app.strategies.qqq_credit_spread import logic as L
        from app.strategies.qqq_credit_spread import store
        row = await store.get_session(self.key, today)
        return chart.session_state(row, datetime.now(L.ET))

    async def chart_overlay(self, session: dict) -> list[dict]:
        """ADR-0028: the short and long strikes and the breakeven (no P&L)."""
        from app.strategies.qqq_credit_spread import chart
        return chart.overlay_lines(session)

    _description_hold = (
        "0DTE QQQ $1-wide ATM credit spread sold on the direction of the first hour and "
        "held to expiry (ADR-0022: no close order, no model, no intraday exit). Orders go "
        "to the Alpaca PAPER "
        "account only; Tastytrade is used for market data."
    )
    _rules_hold = [
        "QQQ only, one $1-wide spread, same-day expiry.",
        "Green first hour (9:30-10:29 ET) sells a put spread; red sells a call spread; "
        "flat first-hour candles are skipped.",
        "Short strike = first-hour close rounded away from spot; long leg $1 further out.",
        "Limit credit at the live option mid, re-priced every 15 s, cancelled if unfilled "
        "10 minutes after 10:30. Minimum credit 0.02.",
        "An action fires only within 10 minutes of its scheduled time; a late start "
        "records it as missed.",
        "Size: the daily fund snapshot (Alpaca equity x this strategy's allocation %) "
        "divided by $1,000 per spread (1 spread when the fund is below $1,000), with no "
        "contract cap.",
        "Hold to expiry: no close order, no stop, no profit target, no model exit. A pin "
        "day (QQQ near or between the strikes at the close) may deliver shares - alerted, "
        "never traded by the app.",
    ]
    entry_logic = "10:30 ET: read the completed first hour and sell the spread against it."
    _exit_logic_hold = (
        "Held to expiry at 16:00 ET (13:00 half days; ADR-0022): no close order. From 15:44 "
        "ET the runner only watches - Alpaca's own near-close liquidation is booked at its "
        "prices - and at 16:04 the day is classified from the 15:59 close: expired "
        "worthless, max loss, or a pin (shares possible). The broker's expiry booking "
        "confirms it the next morning. The old 15:50 close returns with "
        "QQQ_SPREAD_HOLD_TO_EXPIRY=false (after a restart)."
    )
    _description_close = (
        "0DTE QQQ $1-wide ATM credit spread sold on the direction of the first hour and "
        "closed flat at 15:50 (no model, no intraday exit). Orders go to the Alpaca PAPER "
        "account only; Tastytrade is used for market data."
    )
    _rules_close = [
        "QQQ only, one $1-wide spread, same-day expiry.",
        "Green first hour (9:30-10:29 ET) sells a put spread; red sells a call spread; "
        "flat first-hour candles are skipped.",
        "Short strike = first-hour close rounded away from spot; long leg $1 further out.",
        "Limit credit at the live option mid, re-priced every 15 s, cancelled if unfilled "
        "10 minutes after 10:30. Minimum credit 0.02.",
        "An action fires only within 10 minutes of its scheduled time; a late start "
        "records it as missed.",
        "Size: the daily fund snapshot (Alpaca equity x this strategy's allocation %) "
        "divided by $1,000 per spread (1 spread when the fund is below $1,000), with no "
        "contract cap.",
        "Hold to the 15:50 close: no stop, no profit target, no model exit.",
    ]
    _exit_logic_close = (
        "Flat exit only: at 15:50 ET (12:50 half days) the whole spread is closed, walking "
        "the limit from mid to marketable, aiming to be flat by 15:55 ET (12:55 half days). "
        "No model and no earlier exit."
    )

    @property
    def description(self) -> str:       # the card follows the setting (ADR-0022 §6)
        from app.broker.account_mode import live_text
        return live_text(self._description_hold if self.params.hold_to_expiry
                         else self._description_close)

    @property
    def rules(self) -> list[str]:
        return self._rules_hold if self.params.hold_to_expiry else self._rules_close

    @property
    def exit_logic(self) -> str:
        return self._exit_logic_hold if self.params.hold_to_expiry else self._exit_logic_close

    selection_criteria = "Fixed underlying: QQQ."
    backtest_note = ("The daily QQQ backtest uses historical option prices with zero modeled spread "
                     "cost and shows Alpaca broker commissions and estimated fees separately.")

    daemon_label = "com.karan.spreadlive"

    def __init__(self, live_dir: str | Path | None = None,
                 params: QqqSpreadParams | None = None) -> None:
        if live_dir is None:
            from app.config import get_settings
            live_dir = get_settings().qqq_spread_live_dir
        self.live_dir = Path(live_dir).expanduser()
        self._params = params

    @property
    def params(self) -> QqqSpreadParams:
        return self._params or QqqSpreadParams.from_settings()

    # --- engine hooks -------------------------------------------------------
    async def scan(self, universe: list[str]) -> list[Candidate]:
        return []   # fixed underlying; the runner keeps its own daily schedule

    def bar_interval(self) -> str:
        return "1m"

    def execution_label(self) -> str:
        from app.broker.account_mode import account_label
        return account_label()

    def activation_block_reason(self) -> str | None:
        from app.broker import alpaca_client as ac
        p = self.params
        if (errs := p.validate()):
            return f"Invalid QQQ spread settings: {'; '.join(errs)}."
        if (why := self._daemon_paper_copy()) is not None:
            return why
        from app.broker.account_mode import account_label
        acct = account_label()
        if not ac.configured():
            return (f"{acct} keys are not configured (APCA_* in backend/.env)."
                    if acct == "Alpaca paper" else
                    f"{acct} keys are not configured (backend/.env.live).")
        return self._entry_guard()

    def resume_block_reason(self) -> str | None:
        """A QQQ worker that was on always resumes (unless its settings are invalid):
        a refusal here could strand an open spread past 15:55. The runner re-checks
        routing and the daemon's paper copy before each NEW entry, and its exits always
        run."""
        errs = self.params.validate()
        return f"Invalid QQQ spread settings: {'; '.join(errs)}." if errs else None

    def _entry_guard(self) -> str | None:
        """Extra checks before each new entry (the runner calls this at 10:30)."""
        return self._daemon_paper_copy()

    async def classify_held_day(self, day=None) -> str:
        """ADR-0022 KH2: the 16:04 classification as one call (the kill switch pressed
        16:00-16:04 stops the worker). See runner.classify_once for the results; call
        again on "retry"."""
        from app.services.strategy_summary import today_et
        return await self.build_runner().classify_once(day or today_et())

    KILL_CLASSIFY_RETRIES = 40                 # x 15 s: about 10 minutes
    _kill_classify_task = None                 # the one-shot in flight (one at a time)
    _kill_sleep = staticmethod(asyncio.sleep)  # tests replace it

    async def classify_after_kill(self, now=None, *, sleep=None, day=None) -> str | None:
        """KH2: a kill after the bell stopped the worker before its 16:04
        classification. Wait to 16:04:05 if it is earlier, then classify the day,
        calling again every 15 s while it says "retry" (about 10 minutes); alert if it
        still can't. None with the hold setting off or before the bell. Note: in memory
        only - a restart before it runs leaves the day to the next start's stale path."""
        from datetime import datetime, timedelta
        from app.strategies.qqq_credit_spread import logic as L
        sleep = sleep or self._kill_sleep
        now = now or datetime.now(L.ET)
        plan = L.session_plan(day or now.astimezone(L.ET).date())
        if not self.params.hold_to_expiry or plan is None or now < plan.close:
            return None
        target = plan.close + timedelta(minutes=4, seconds=5)
        if now < target:
            await sleep((target - now).total_seconds())
        res = None
        for _ in range(self.KILL_CLASSIFY_RETRIES):
            res = await self.classify_held_day(plan.day)
            if res not in ("retry", "too_early"):
                return res
            await sleep(15)
        from app.services.alerts import send_alert
        await send_alert("qqq_spread", f"QQQ spread {plan.day}: the 16:04 classification "
                         f"after the kill switch could not finish (Alpaca unreachable, "
                         f"still {res!r}); the day stays open - check the {_acct()} "
                         f"account and start the QQQ worker to classify it", None)
        return res

    async def shutdown(self) -> None:
        """App shutdown: end a classification still waiting after a kill. The day stays as
        it is and the next start settles it."""
        task = self._kill_classify_task
        if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
            task.cancel()
            await asyncio.wait({task}, timeout=10.0)

    async def _classify_after_kill_guarded(self, now, day) -> str | None:
        try:
            return await self.classify_after_kill(now, day=day)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never silent
            logger.exception("QQQ 16:04 classification after the kill failed")
            from app.services.alerts import send_alert
            await send_alert("qqq_spread", f"QQQ spread {day}: the 16:04 classification "
                             f"after the kill switch failed ({type(exc).__name__}: {exc}) - "
                             f"check the day", None)
            return None

    async def schedule_kill_classification(self, pressed_at=None):
        """Fire-and-forget classification from the kill handler, decided by the day's
        state, not a clock window: hold on, after the bell, today's row still holding
        and not yet classified. One at a time: a second kill reuses the one in flight.
        None when nothing needs it."""
        from datetime import datetime
        from app.strategies.qqq_credit_spread import logic as L
        from app.strategies.qqq_credit_spread import store
        if not self.params.hold_to_expiry:
            return None
        task = self._kill_classify_task
        if task is not None and not task.done():
            return task
        now = pressed_at or datetime.now(L.ET)
        plan = L.session_plan(now.astimezone(L.ET).date())
        if plan is None or now < plan.close:
            return None                       # before the bell the kill flattens (KH1)
        sess = await store.get_session(self.key, plan.day)
        if (not sess or sess["status"] not in ("entering", "open", "closing")
                or (sess.get("data") or {}).get("after_close_alerted")):
            return None
        task = asyncio.get_running_loop().create_task(
            self._classify_after_kill_guarded(now, plan.day))
        self._kill_classify_task = task                # keep a reference while it runs
        return task

    async def after_kill_reconcile(self) -> list[str]:
        """K1 (PR B), called by the kill switch after flatten_all (BACKEND's kill path,
        with a timeout and a second pass): reconcile today's QQQ session - the app's own
        close orders resolved (cancelled if working, booked if filled), the ledger
        re-read before the bell. Returns the problems it could not resolve ([] = clean)."""
        from app.services.strategy_summary import today_et
        return await self.build_runner().after_kill_reconcile(today_et())

    def build_runner(self):
        return self._runner()

    def _runner(self, *, name: str | None = None, gate=None):
        """``name`` and ``gate`` (clock -> EntryGate): only a second QQQ spread has them."""
        from app.services.alerts import send_alert
        from app.services.journal import log_event
        from app.strategies.qqq_credit_spread import store
        from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
        from app.strategies.qqq_credit_spread.feed import TastytradeSpreadFeed
        from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner, RealClock

        from app.services import fund_allocation
        p, clock = self.params, RealClock()
        return QqqSpreadRunner(
            self.key, p, TastytradeSpreadFeed(), AlpacaSpreadBroker(self.key), clock,
            name=name, gate=gate and gate(clock),
            store=store, alert_fn=send_alert, log_fn=log_event,
            entry_guard_fn=self._entry_guard, entries_paused_fn=self._entries_paused,
            fund_fn=lambda d: fund_allocation.fund_sizing(self.key, d))

    async def run_live(self) -> None:
        """Engine entry point (dispatched first by ``engine.worker.run_strategy``)."""
        await self.build_runner().run_forever()
        await self._finish_pause()

    # --- managed exit (the user, 2026-12-16: "Manage until close"; XSP's semantics) ----
    async def notices(self) -> list[dict]:
        """ADR-0022 §10: the red banner while QQQ shares delivered by a pin day stay
        open, and from 16:04 on a pin day before the broker's booking (DB only)."""
        from app.strategies.qqq_credit_spread import expiry, store
        lots = await expiry.delivered_shares()
        if not lots:
            return []
        def what(xs):
            return ", ".join(f"{x['quantity']:+d} QQQ ({x['session_date']})" for x in xs)
        held = [x for x in lots if not x.get("expected")]
        coming = [x for x in lots if x.get("expected")]
        parts = []
        if held:
            sizes = [x["quantity"] for x in held]
            side = min(sizes) if min(sizes) > 0 or max(sizes) < 0 else 0
            parts.append(f"Open QQQ shares from a pin day: {what(held)}. "
                         f"{store.shares_advice(side)}")
        if coming:
            parts.append(f"QQQ shares may be delivered tomorrow from a pin day: {what(coming)}.")
        return [{"strategy_key": self.key, "kind": "delivered_shares", "level": "warn",
                 "text": " ".join(parts + [expiry.XSP_BUYING_POWER_NOTE]),
                 "data": {"lots": lots}}]

    async def has_unfinished_session(self) -> bool:
        from app.strategies.qqq_credit_spread import store
        return await store.has_unfinished(self.key)

    async def _entries_paused(self) -> bool:
        """Pause/Stop sets "exiting" (a session in flight) or "stopped": no new entry."""
        from app.db.base import session_scope
        from app.db.models import StrategyState
        async with session_scope() as session:
            state = await session.get(StrategyState, self.key)
            return state is None or state.status in ("stopped", "exiting")

    async def manage_existing(self) -> None:
        """Finish the session in flight (entry order to fill or cancel, the 15:50 close,
        the 15:55 last resort, 16:04's held handling), then leave the strategy stopped."""
        await self.build_runner().run_forever(manage_only=True)
        await self._finish_pause()

    async def entry_state(self) -> dict:
        """What is left of today's entry, for Pause's answer: ``order``: "may_fill" (one is on its
        way, working, or its end isn't confirmed), "cancelled" or "none"; ``order_ids``: the ones
        that may fill, as far as known; ``held``: the spreads held, None while that isn't known
        (an order whose end is open may have filled already)."""
        from app.services.strategy_summary import today_et
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, today_et())
        data = (sess or {}).get("data") or {}
        status = (sess or {}).get("status")
        left, lost = data.get("unsettled") or [], data.get("lost")
        order = ("may_fill" if status == "entering" or left or lost else
                 "cancelled" if status == "skipped" and
                 (data.get("entry_order") or {}).get("order_ids") else "none")
        if left:
            held = None
        elif status in ("open", "closing", "expiry_pending"):
            held = int(data.get("open_qty") or 0)
        elif lost:
            held = None
        else:
            held = 0 if status in (None, "pending", "skipped", "missed", "failed", "closed",
                                   "settled") else None
        out = {"order": order, "order_ids": [str(m["id"]) for m in left if m.get("id")],
               "held": held}
        if lost and status != "entering" and not left:
            out["lost"] = True                   # only an order Alpaca never confirmed
        return out

    async def _finish_pause(self) -> None:
        from sqlalchemy import update
        from app.db.base import session_scope
        from app.db.models import StrategyState
        async with session_scope() as session:
            await session.execute(update(StrategyState).where(
                StrategyState.key == self.key, StrategyState.status == "exiting"
            ).values(status="stopped"))

    # --- Strategies screen ----------------------------------------------------
    async def research_record(self) -> dict | None:
        from app.services.strategy_summary import session_record
        from app.services.unpriced import unpriced_days
        from app.strategies.qqq_credit_spread import store
        return session_record(await store.recent_sessions(self.key, 1000),
                              await unpriced_days(self.key))

    async def session_rows(self) -> list[dict] | None:
        from app.strategies.qqq_credit_spread import store
        return await store.recent_sessions(self.key, 5000)

    async def session_pnl_today(self, today) -> float | None:
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, today)
        if sess and sess.get("realized_pnl") is not None:
            return round(sess["realized_pnl"], 2)
        return None

    async def end_entry_wait(self, reason: str) -> list:
        """Called by a deliberate pause/stop (strategy_controls.pause) and the kill switch
        (dashboard._end_entry_waits), after the worker is cancelled: today's session still
        waiting at the signal for clean data (``data.entry_waiting``, no entry order) ends
        as skipped with ``reason``, so a later Start does not resume the wait and enter
        late. A crash or service restart does not call this, so it resumes. Returns the
        session dates ended."""
        from app.services.journal import log_event
        from app.services.strategy_summary import today_et
        from app.strategies.qqq_credit_spread import store
        day = today_et()
        sess = await store.get_session(self.key, day)
        if (not sess or sess["status"] != "pending"
                or not sess["data"].get("entry_waiting") or sess["data"].get("entry_order")):
            return []
        sess["status"], sess["reason"] = "skipped", reason
        await store.save(sess)
        await log_event(f"QQQ spread {day}: skipped - {reason}", category="decision",
                        strategy_key=self.key)
        return [day.isoformat()]

    async def held_state(self, day) -> dict:
        """The day's held-to-expiry fields for the /api/strategies session block
        (strategy_directory.held_of), only while the day is still awaiting expiry:
        {} on any other day or once the expiry has been booked."""
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, day)
        return ({**_held_fields(sess["data"], sess["status"]), **_closed_outside(self.key, sess)}
                if sess else {})

    async def session_today(self, today) -> dict | None:
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, today)
        return ({"status": sess["status"], "reason": sess["reason"],
                 "realized_pnl": sess["realized_pnl"],
                 **_held_fields(sess["data"], sess["status"]),
                 **_closed_outside(self.key, sess)}
                if sess else None)

    def schedule(self, day) -> list[dict]:
        from app.strategies.qqq_credit_spread import logic as L
        p = self.params
        plan = L.session_plan(day, p.final_close_seconds, p.close_deadline_seconds)
        if plan is None:
            return []
        if p.hold_to_expiry:
            return [{"kind": "entry", "label": "Sell the first-hour spread",
                     "at": plan.entry.isoformat()},
                    {"kind": "exit", "label": "Holds to expiry", "at": plan.close.isoformat(),
                     "hold_to_expiry": True}]
        return [{"kind": "entry", "label": "Sell the first-hour spread", "at": plan.entry.isoformat()},
                {"kind": "exit", "label": "Flat exit", "at": plan.final_close.isoformat(),
                 "hold_to_expiry": False},
                {"kind": "deadline", "label": "Flat by", "at": plan.close_deadline.isoformat()}]

    async def sizing(self, state) -> dict | None:
        """Read-only: today's fund snapshot (or a live preview when none exists yet) and
        the spreads it sizes. No max_contracts cap applies live. Never creates a snapshot."""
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
                        "max_units": pv.get("max_units")}}     # the live cap; None = uncapped
        if pv["amount"] is not None:
            out.update(percent=pv["percent"], equity=pv["equity"])
        return out

    async def risk_view(self) -> dict | None:
        """The spread's real risk state: it has no halt flag and no daily-loss stop (its
        loss is capped by the spread itself; it is held to expiry, or closed at 15:50 with the
        hold setting off); today's booked P&L,
        the fund it sizes from, and today's max loss once entered."""
        from app.services import fund_allocation as fa
        from app.services.strategy_risk import own_risk
        from app.services.strategy_summary import today_et
        from app.strategies.qqq_credit_spread import logic as L
        from app.strategies.qqq_credit_spread import store
        today = today_et()
        sess = await store.get_session(self.key, today)
        pv = await fa.preview_sizing(self.key, today)
        d = (sess or {}).get("data") or {}
        credit, qty = d.get("filled_credit"), int(d.get("entry_quantity") or 0)
        max_loss = ((L.WIDTH - float(credit)) * 100 * qty
                    if credit is not None and qty else None)
        realized = (sess or {}).get("realized_pnl")
        return own_risk(
            equity=pv["amount"], equity_source="daily fund snapshot (Alpaca net liquidation "
            "x allocation %)", equity_basis=pv["basis"],
            halted=False, halt_reason=None,
            realized_today=realized if realized is not None else 0.0,
            daily_loss_limit=None,
            daily_loss_rule=("none: the loss is capped by the spread (width minus credit) and "
                             + ("it is held to expiry (a pin day may deliver shares)"
                                if self.params.hold_to_expiry else "it closes by 15:55 ET")),
            max_risk=max_loss,
            max_risk_rule=f"today's spread max loss at entry ((${L.WIDTH:.2f} width minus "
                          "the filled credit) x 100 x spreads)",
            open_positions=int(d.get("open_qty") or 0),
            session_status=(sess or {}).get("status"))

    async def booked_fees(self, day) -> float:
        """ADR-0012: the same-day fee estimate booked for ``day`` (the session's
        ``data.fees``), for BACKEND's next-day true-up (strategy_fee_actuals). 0.0 when
        the day has no session or no fills."""
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, day)
        return round(float(((sess or {}).get("data") or {}).get("fees") or 0.0), 2)

    async def entry_credit(self, today) -> dict | None:
        """Today's entry for the P&L cards (BACKEND's ``session.entry_credit``): the net
        credit per spread that filled, and the contracts entered (not what's still
        open, so it survives the close). None when the day has no filled entry, or its
        fill had no price."""
        from app.strategies.qqq_credit_spread import store
        sess = await store.get_session(self.key, today)
        d = (sess or {}).get("data") or {}
        credit, qty = d.get("filled_credit"), d.get("entry_quantity")
        if credit is None or not qty:
            return None
        # Only an actual fill: with no fill price the runner stores the LIMIT as
        # filled_credit (filled_credit_source "limit"), which is not what was received.
        if (d.get("entry_order") or {}).get("fill_price") is None:
            return None
        return {"per_unit": float(credit), "quantity": int(qty), "multiplier": 100}

    async def status_view(self) -> dict:
        from app.strategies.qqq_credit_spread import store
        sessions = []
        for s in await store.recent_sessions(self.key, 10):
            d = s["data"]
            sig = d.get("signal") or {}
            sessions.append({
                "session_date": s["session_date"].isoformat(),
                "status": s["status"], "reason": s["reason"],
                "realized_pnl": s["realized_pnl"],
                "spread": ({"right": sig.get("right"), "short_symbol": sig.get("short_symbol"),
                            "long_symbol": sig.get("long_symbol"),
                            "short_strike": sig.get("short_strike"),
                            "long_strike": sig.get("long_strike")} if sig else None),
                "quantity": d.get("open_qty", d.get("quantity")),
                # Contracts entered: stays after the close (quantity is what's open).
                "entry_quantity": d.get("entry_quantity"),
                "filled_credit": d.get("filled_credit"),
                "exit_debit": d.get("exit_debit"),
                **_held_fields(d, s["status"]), **_closed_outside(self.key, s),
            })
        p = self.params
        return {"execution": self.execution_label(), "daemon": self.daemon_status(),
                # Live size comes from the fund snapshot (see sizing()); the detail
                # endpoint reports it, so no fixed-size key is returned here.
                "sessions": sessions}

    # --- the external daemon (read-only) --------------------------------------
    def daemon_status(self) -> dict:
        running, pid = self._daemon_running()
        cmd = self._process_command(pid) if running and pid else None
        return {"label": self.daemon_label, "running": running, "pid": pid,
                "alpaca_paper_copy": (None if cmd is None else "--alpaca-paper" in cmd)}

    def _daemon_paper_copy(self) -> str | None:
        """Refusal reason while the daemon's own Alpaca paper copy is (or may be) on."""
        running, pid = self._daemon_running()
        if not running:
            return None
        cmd = self._process_command(pid) if pid else None
        if cmd is None:
            return (f"{self.daemon_label} is running and its command line cannot be read, "
                    "so its Alpaca paper copy may be on (same paper account). Refusing.")
        if "--alpaca-paper" in cmd:
            return (f"{self.daemon_label} (pid {pid}) still runs with --alpaca-paper: its paper "
                    "copy trades the same Alpaca paper account. Drop that flag first.")
        return None

    @staticmethod
    def _process_command(pid: int | None) -> str | None:
        """The daemon's command line (``ps``), or None when it can't be read.

        Every /api/strategies request asked this (it spawned ``ps`` twice per call, on
        the event loop) and under heavy machine load each spawn took seconds. A command
        line that WAS read is cached for ``_PS_CACHE_SECONDS`` per pid: a daemon
        restarted (say with --alpaca-paper) has a new pid and is read afresh. An
        unreadable result is never cached, so the check keeps failing closed."""
        if not pid:
            return None
        now = _monotonic()
        hit = _PS_CACHE.get(pid)
        if hit is not None and now - hit[0] < _PS_CACHE_SECONDS:
            return hit[1]
        try:
            out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        cmd = out.stdout.strip() or None
        if cmd is not None:
            _PS_CACHE.clear()               # only the current daemon's pid matters
            _PS_CACHE[pid] = (now, cmd)
        return cmd

    def _lock_path(self) -> Path:
        return self.live_dir / "state" / ".live_strategy.lock"

    def _daemon_running(self) -> tuple[bool, int | None]:
        """(running, pid) from the runner's single-instance lock. No lock = not running.
        A lock we cannot read or parse counts as running (fail closed)."""
        lock = self._lock_path()
        if not lock.exists():
            return False, None
        try:
            pid = int(lock.read_text().strip())
        except (OSError, ValueError):
            return True, None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, pid
        except OSError:  # e.g. PermissionError: the pid exists
            return True, pid
        return True, pid


# Statuses in which a 15:55 held-to-expiry note still describes the day: holding until
# the close, then expiry_pending. Closed (the capped order filled after all), settled
# (expiry booked) or error (it left the money) never show it.
HELD_VISIBLE = ("open", "closing", "expiry_pending")


def _held_fields(data: dict, status: str) -> dict:
    """A spread held to expiry at max loss (runner._note_held_to_expiry), for the
    dashboard: the expected P&L at expiry, what it waits on, the day it should book
    and why, plus ``pnl_status: "provisional"`` once the max loss is booked as the
    day's realized P&L. Empty for any other day, and once the day ended any other way."""
    held = (data or {}).get("held_to_expiry")
    if not held or status not in HELD_VISIBLE:
        return {}
    out = {"held_kind": held.get("kind") or "itm",          # pre-ADR-0022 notes: max loss
           "held_expected_pnl": held.get("expected_pnl"),
           "held_settles": held.get("settles"),
           "held_settles_on": held.get("settles_on"),
           "held_reason": held.get("reason")}
    # After the close the day's realized_pnl is the max loss, booked provisionally
    # (runner._book_provisional) until the broker's exercise/assignment is booked.
    if status == "expiry_pending" and (data or {}).get("provisional_pnl"):
        out["pnl_status"] = "provisional"
    return out


def _closed_outside(key: str, sess: dict) -> dict:
    """Part H: the day's spread was closed at Alpaca, not by the app."""
    from app.strategies.qqq_credit_spread import hand_closes
    return hand_closes.shown(key, sess["session_date"], sess["status"], sess["reason"], sess["data"])


def _acct() -> str:
    from app.broker.account_mode import account_label
    return account_label()
