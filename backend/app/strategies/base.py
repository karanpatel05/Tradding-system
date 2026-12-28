"""Base strategy contract.

A concrete strategy fills in ``ready = True`` plus the overview/criteria metadata
and the ``scan``/``evaluate`` logic. Until then it stays "Coming Soon" and the
engine/API treat it as not tradable.

The engine only ever talks to this interface, so dropping in real logic later
requires no engine changes (the whole point of the scaffold).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Candidate:
    """A ranked stock candidate produced by a scan."""

    symbol: str
    score: float
    reason: str = ""
    metrics: dict = field(default_factory=dict)


class BaseStrategy(ABC):
    #: Stable key, e.g. "strategy_1".
    key: str = ""
    #: Human-readable name.
    name: str = ""
    #: Flip to True once real rules exist. Gates activation/allocation everywhere.
    ready: bool = False
    #: True when the strategy executes outside this app (shown, never run here).
    external_runner: bool = False
    archived: bool = False
    #: True for a strategy only the user may give money to (ADR-0032): with nothing saved its
    #: cap is 0 and its share of the fund is 0%, and it takes no part in the equal split.
    off_by_default: bool = False
    #: Set when the app's equity backtester does not apply to this strategy; the
    #: backtest routes then return this note instead of running it.
    backtest_note: str | None = None
    #: True when pausing stops new entries but keeps managing an open session until it
    #: finishes (status "exiting"), instead of stopping the worker outright.
    managed_exit: bool = False

    # --- metadata (shown in the Strategy tab once ready) ------------------
    #: Short category under the name in the Strategies table, e.g. "Options".
    category: str = ""
    #: Symbols the strategy trades (fixed underlyings); empty when it scans.
    universe: tuple[str, ...] = ()
    description: str = "Coming Soon"
    rules: list[str] = []
    entry_logic: str = ""
    exit_logic: str = ""
    selection_criteria: str = ""

    def overview(self) -> dict:
        """Strategy-tab overview. Returns a Coming-Soon shell when not ready."""
        if not self.ready:
            return {"key": self.key, "name": self.name, "ready": False,
                    "status": "Coming Soon"}
        return {
            "key": self.key,
            "name": self.name,
            "ready": True,
            "description": self.description,
            "rules": self.rules,
            "entry_logic": self.entry_logic,
            "exit_logic": self.exit_logic,
            "selection_criteria": self.selection_criteria,
        }

    def execution_label(self) -> str:
        """Where this strategy's orders go, for the Strategies screen."""
        if self.external_runner:
            return "External runner"
        from app.broker import alpaca_client as ac
        from app.broker.account_mode import account_label
        label = account_label()                  # "Alpaca paper" / "Alpaca LIVE"
        return label if ac.configured() else f"{label} (keys missing)"

    def extra_detail(self) -> dict:
        """More fields for ``GET /api/strategies/{key}``, only for this strategy."""
        return {}

    async def research_record(self) -> dict | None:
        """Research snapshot from a strategy's own session store, or None to let the
        Strategies screen fall back to the stored backtest / trade ledger."""
        return None

    async def session_pnl_today(self, today) -> float | None:
        """Realized P&L today from the strategy's own records, or None for the ledger."""
        return None

    async def entry_credit(self, today) -> dict | None:
        """Today's entry as ``{"per_unit": net credit per unit as filled, "quantity":
        units entered (not what is still open), "multiplier": 100}``, or None when there
        was no entry today. Never derived from realized P&L. Strategies that sell for a
        credit override it; the directory adds the total."""
        return None

    async def risk_view(self) -> dict | None:
        """The strategy's OWN risk state for ``GET /api/strategies/{key}/risk``, when it
        runs its own risk rules (its own runner, halt and loss limit). None: the generic
        RiskEngine snapshot (capital allocation) applies. Display only; gates nothing."""
        return None

    async def booked_fees(self, day) -> float | None:
        """The fees ($) this strategy booked in its own store for ``day``: its same-day
        estimate, which the fee reconciler compares with Alpaca's actual fees (ADR-0012).
        None/0 when it books none."""
        return None

    async def session_rows(self) -> list[dict] | None:
        """Every session row from the strategy's own store (one per day), for the
        year/month/day P&L view; None to use the trade ledger instead."""
        return None

    async def session_today(self, today) -> dict | None:
        """Today's row from the strategy's own session store ({status, reason,
        realized_pnl}), or None when it keeps no session store."""
        return None

    def schedule(self, day) -> list[dict]:
        """Scheduled actions for ``day`` as ``{kind, label, at}`` (ET ISO times), or
        an empty list when the strategy has no fixed timetable or the market is shut.
        Every ``kind: "exit"`` item also carries ``hold_to_expiry: bool``: true when the
        position is held to expiration at ``at`` (no closing order), false when it is
        closed by an order then. Clients read this flag, never the label text."""
        return []

    #: Chart symbols this strategy overlays (ADR-0028), e.g. ("QQQ",). Empty: none.
    chart_symbols: tuple[str, ...] = ()

    async def chart_session(self, today) -> dict | None:
        """Today's session for the chart overlay (ADR-0028), or None with no session:
        ``{"state": "open"|"expiring"|"settled", "entry_time": aware datetime|None,
        optional "close_time": aware datetime, optional "banner": "pin"|"shares"|None,
        ...}``; the whole dict is passed to ``chart_overlay``. The default reads
        ``session_today``: no row or a status before any order (pending, waiting,
        skipped, missed, failed) is no position; closed/settled is settled;
        expiry_pending is expiring; anything else, error included (legs may still be
        open), is open before the session close and expiring from it until booked.
        Strategies override it with their own mapping (QQQ LIVE, XSP)."""
        from datetime import datetime

        from app.services.market import ET, regular_session_close

        sess = await self.session_today(today)
        if not sess:
            return None
        status = sess.get("status")
        if status in ("pending", "waiting", "skipped", "missed", "failed", "not_entered"):
            return None
        if status in ("closed", "settled"):
            state = "settled"
        elif status == "expiry_pending":
            state = "expiring"
        else:
            close = regular_session_close(today)
            state = ("expiring" if close is not None and datetime.now(ET) >= close
                     else "open")
        return {**sess, "state": state, "entry_time": sess.get("entry_time")}

    async def chart_overlay(self, session: dict) -> list[dict]:
        """Price lines for the chart (ADR-0028): ``[{price, kind, label}]`` with kind
        short|long|body|wing|breakeven. Empty by default; QQQ LIVE and XSP implement it."""
        return []

    async def notices(self) -> list[dict]:
        """App-wide banner notices from this strategy (DB reads only - the strategy
        list polls them): [{strategy_key, kind, level, text, data}]. None by default."""
        return []

    async def has_unfinished_session(self) -> bool:
        """True while a managed-exit strategy still holds a session to finish."""
        return False

    async def sizing(self, state) -> dict | None:
        """How the runner sizes positions. The default is the dollar budget stored in
        ``capital_allocation``, editable from the Strategies screen."""
        if not self.ready or self.external_runner:
            return None
        amount = float(state.capital_allocation or 0.0) if state else 0.0
        return {"method": "allocation", "editable": not self.archived,
                "amount": amount, "budget": amount, "applies_to_allocated_capital": True,
                "source": "capital_allocation", "units": None, "unit_label": None, "rule": None}

    def activation_block_reason(self) -> str | None:
        """Why this (ready) strategy must not be switched ON right now, or None.
        Non-None refuses activation (409)."""
        return None

    def resume_block_reason(self) -> str | None:
        """Why a strategy that WAS on must not be restarted at boot, or None. Defaults
        to the activation check. A strategy that can hold positions overrides it so a
        transient refusal never strands an open position (its runner then gates new
        entries itself while exits keep running)."""
        return self.activation_block_reason()

    # --- engine hooks (implemented by ready strategies) -------------------
    @abstractmethod
    async def scan(self, universe: list[str]) -> list[Candidate]:
        """Rank the universe and return scored candidates (best first)."""
        raise NotImplementedError

    async def select_best(self, universe: list[str]) -> Candidate | None:
        """Pick the single best-fit stock for this strategy, or None."""
        candidates = await self.scan(universe)
        return candidates[0] if candidates else None

    # --- resilience hooks (data gap gate + proactive backfill) ------------
    def bar_interval(self) -> str:
        """Candle interval the live loop acts on (for the data gap gate)."""
        return "5m"

    def backfill_specs(self, selected_symbol: str | None) -> list[tuple[str, str]]:
        """(symbol, interval) pairs to force-refresh after a reconnect. Default: none."""
        return []


class ComingSoonStrategy(BaseStrategy):
    """Placeholder used for the 5 not-yet-implemented strategies. Its scan raises,
    which is fine because the engine refuses to run a not-ready strategy."""

    ready = False

    def __init__(self, key: str, name: str) -> None:
        self.key = key
        self.name = name

    async def scan(self, universe: list[str]):  # pragma: no cover - never called
        raise NotImplementedError(f"{self.key} has no logic yet (Coming Soon).")
