"""What a second QQQ spread must ask before it enters (ADR-0032). Types only.

The runner asks an ``EntryGate``; the gate reads the facts and answers. Main has no gate
(``None``), and then the runner makes not one read, wait or save it didn't make before.

The gate never raises and answers within 3 seconds. What it can't read is "wait", with the
reason. It sends nothing and saves nothing."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.strategies.qqq_credit_spread.logic import SessionPlan, Signal

GO, WAIT, NO = "go", "wait", "no"


@dataclass(frozen=True)
class Said:
    decision: str                 # GO | WAIT | NO; anything else counts as WAIT
    reason: str                   # plain words, shown to the user as they are
    alert: bool = False           # a person should hear about this one while it lasts


@dataclass(frozen=True)
class Chosen:
    said: Said
    signal: Signal | None = None  # with GO: this strategy's own strikes and contract names
    moved_by: int = 0             # whole strikes further out than its own rule gave


@dataclass(frozen=True)
class Own:
    """What this strategy itself has at Alpaca today, so the account check doesn't take it
    for somebody else's."""
    order_ids: frozenset[str] = frozenset()               # Alpaca's ids and our tagged client ids
    held: Mapping[str, int] = field(default_factory=dict)  # contract -> signed quantity it filled


class EntryGate(Protocol):
    async def signal(self, plan: SessionPlan, bars: Callable[[], Awaitable[list[dict]]]) -> Chosen:
        """Today's strikes. GO only once this strategy may also start: until then the runner
        reads no price. ``bars`` is called only when main has no signal."""

    async def room(self, plan: SessionPlan, qty: int) -> tuple[int | None, str]:
        """How many of ``qty`` the limit for both spreads leaves, and why. None: can't be read,
        so wait. 0: nothing today."""

    async def may_send(self, plan: SessionPlan, signal: Signal, qty: int, own: Own) -> Said:
        """Directly before the first order, and before another after a refused or lost one.
        ``qty``: what would still be sent."""

    async def may_replace(self, plan: SessionPlan, signal: Signal, remaining: int,
                          more: float) -> Said:
        """Before a working order is replaced at a lower credit. ``more``: the dollars it ties
        up beyond the order it replaces. WAIT: the working order stays as it is."""
