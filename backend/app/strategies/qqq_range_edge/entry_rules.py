"""May range-edge enter now? (ADR-0032 sections 1 and 3.) Pure: no clock, network or database;
the caller reads everything and passes it in.

Asked in this order, each time before an entry order is sent: ``strikes``, ``may_start``,
``money``, ``account``. Each answers "go", "wait" or "no" with the reason in plain words.
Anything missing, unreadable or unknown is "wait", never "go". Nothing here says "no" by
itself: ``last_word`` turns a "wait" into a "no" when the time to enter has run out.

"Main" is the ``qqq_credit_spread`` strategy. A row is ``(status, data)`` of its saved day."""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime

from app.strategies.qqq_range_edge import rule

GO, WAIT, NO = "go", "wait", "no"
WORST = 100.0                   # dollars one spread can lose. The whole $1 width: main's limit,
#                                 and so its credit, can still move while it is entering.
Row = tuple[str, Mapping]

# Every status a QQQ day can have (qqq_credit_spread.store). One that isn't here is "wait".
_SENT = frozenset({"entering", "open", "closing", "closed", "expiry_pending", "settled",
                   "shares_open", "error"})
_NOT_SENT = frozenset({"skipped", "missed", "failed"})
# The XSP fly's (iron_fly.store). "waiting" has sent nothing yet, but can at any moment.
_XSP_ENTERING = frozenset({"waiting", "entering"})
_XSP_DONE = frozenset({"open", "settled", "closed", "skipped", "missed", "failed", "killed", "error"})
# Alpaca orders that can't fill any more.
_ORDER_OVER = frozenset({"filled", "canceled", "cancelled", "expired", "rejected", "replaced", "done_for_day"})


@dataclass(frozen=True)
class Answer:
    decision: str
    reason: str
    alert: bool = False         # a person should hear about this one while it lasts

    @property
    def go(self) -> bool:
        return self.decision == GO


@dataclass(frozen=True)
class Pick:
    """The strikes, when the answer is "go". ``own``: main has no signal today, so its strike
    was worked out by range-edge."""
    answer: Answer
    right: str | None = None
    strikes: rule.Strikes | None = None
    own: bool = False


def last_word(answer: Answer, now: datetime, until: datetime) -> Answer:
    """At the last entry time a "wait" becomes a "no" that says why, and alerts."""
    if answer.decision == WAIT and now >= until:
        return Answer(NO, f"No entry today: {answer.reason}", alert=True)
    return answer


# --- main's day -------------------------------------------------------------------------------

def _count(value) -> int | None:
    """A saved number of spreads, or None when it isn't one."""
    ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return int(value) if ok and value >= 0 and value == int(value) else None


def main_finished(row: Row | None) -> bool:
    """Main's entry is over: no order of it can fill any more, and none will be sent."""
    if row is None:
        return False
    status, data = row
    return status in _NOT_SENT | _SENT - {"entering"} and not data.get("entry_working") and not data.get("unsettled")


def main_unfilled(row: Row | None, *, running: bool) -> int | None:
    """How many of main's spreads can still need money, or None when that isn't known. The row
    can be late, but only ever shows too few filled. ``running``: main's worker is; when it
    isn't, nothing keeps the row up to date, so an unfinished entry counts in full."""
    if main_finished(row):
        return 0
    if row is None:
        return None
    status, data = row
    size = _count(data.get("entry_target") if data.get("entry_target") is not None else data.get("sized_qty"))
    if not size or status not in _SENT:
        return None
    if status == "entering" or not running:
        return size
    filled = _count(data.get("entry_quantity", 0))
    return None if filled is None else max(0, size - filled)


# --- the four questions -----------------------------------------------------------------------

def strikes(day: date, now: datetime, main: Row | None, *, row_by: datetime, own: Mapping | None = None) -> Pick:
    """Range-edge's strikes, once main's can't change any more. A signal saved on a "pending"
    day can: after a restart that day works it out again. ``row_by``: main can't start its day
    after this. ``own``: main's signal as range-edge works it out, used only when main's day
    ended without one, or never began."""
    def wait(reason: str) -> Pick:
        return Pick(Answer(WAIT, reason))
    status, data = main or (None, {})
    if status == "pending":
        return wait("the main spread hasn't started its entry, so its strikes can still change")
    if status is None and now <= row_by:
        return wait("the main spread hasn't begun its day yet")
    if status is not None and status not in _SENT | _NOT_SENT:
        return wait(f"the main spread's day has a status this version doesn't know ({status})")
    signal, worked_out = data.get("signal"), False
    if not signal:
        if status in _SENT:
            return wait("the main spread's day has no saved signal")
        signal, worked_out = own, True
    if not signal:
        return wait("the first hour's signal isn't worked out yet")
    try:
        if str(signal["session_date"]) != day.isoformat():
            return wait("the main spread's saved signal is from another day")
        right = signal["right"]
        found = rule.strikes(right, float(signal["first_hour_high"]), float(signal["first_hour_low"]),
                             float(signal["short_strike"]))
    except (KeyError, TypeError, ValueError):
        return wait("the first hour's signal can't be read")
    return Pick(Answer(GO, f"sell {found.short:g}, buy {found.long:g}"), right, found, worked_out)


def may_start(now: datetime, main: Row | None, *, start: datetime, xsp: str | None) -> Answer:
    """Main goes first: range-edge starts when main's entry is over, or at ``start`` (10:31).
    An XSP entry goes first too, for as long as it takes. ``xsp``: today's status, None without
    a day."""
    if xsp is not None and xsp not in _XSP_DONE:
        why = "" if xsp in _XSP_ENTERING else f" (it has a status this version doesn't know: {xsp})"
        return Answer(WAIT, f"the XSP fly's entry isn't finished{why}")
    if not main_finished(main) and now < start:
        return Answer(WAIT, "the main spread goes first")
    return Answer(GO, "its turn")


def money(buying_power: float | None, spreads: int, unfilled: int | None) -> Answer:
    """Enough for range-edge's own worst loss and main's, for every spread main hasn't recorded
    as filled (``main_unfilled``). ``buying_power``: Alpaca's options buying power."""
    if spreads < 1:
        raise ValueError("range-edge has no size")
    if unfilled is None:
        return Answer(WAIT, "it isn't known how much money the main spread still needs")
    ok = isinstance(buying_power, int | float) and not isinstance(buying_power, bool)
    if not ok or not math.isfinite(buying_power):
        return Answer(WAIT, "Alpaca's buying power can't be read")
    need = WORST * (spreads + unfilled)
    if buying_power < need:
        rest = f", ${WORST * unfilled:,.0f} of it for the main spread" if unfilled else ""
        return Answer(WAIT, f"not enough buying power: it needs ${need:,.0f}{rest}")
    return Answer(GO, "enough buying power")


def _name(symbol) -> str:
    return str(symbol or "").replace(" ", "").upper()


def _working(orders: Iterable[Mapping]) -> set[str]:
    """Every contract named by an order, or a leg of one, that can still fill. An order without
    a status counts."""
    out: set[str] = set()
    for o in orders:
        if str(o.get("status") or "").lower() not in _ORDER_OVER:
            out.add(_name(o.get("symbol")))
            out |= {_name(leg.get("symbol")) for leg in o.get("legs") or []}
    return out


def account(contracts: Iterable[str], positions: Mapping[str, Mapping] | None,
            orders: Iterable[Mapping] | None) -> Answer:
    """Nobody else holds or is trading range-edge's two contracts: a shared contract would leave
    no way to tell whose fill is whose. The whole account, not only the app's own orders.
    ``positions`` as ``ledger.account_positions`` gives them, ``orders`` as Alpaca does; None
    when they couldn't be read in full."""
    mine = {_name(c) for c in contracts}
    if len(mine) != 2 or "" in mine:
        raise ValueError("range-edge trades exactly two contracts")
    if positions is None or orders is None:
        return Answer(WAIT, "the account's positions and orders can't be read", alert=True)
    held = mine & {_name(s) for s, p in positions.items() if p.get("qty") != 0}
    if held:
        return Answer(WAIT, f"the account already holds {', '.join(sorted(held))}", alert=True)
    if busy := mine & _working(orders):
        return Answer(WAIT, f"the account has a working order on {', '.join(sorted(busy))}", alert=True)
    return Answer(GO, "nobody else has its contracts")
