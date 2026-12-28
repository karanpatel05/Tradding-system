"""May range-edge enter now? (ADR-0032 sections 1 and 3.) Pure: no clock, network or database;
the caller reads everything and passes it in.

Asked in this order: ``strikes`` once, then before an entry order is sent, and before another one
when none of its own is working any more, ``may_start``, ``money`` and ``account``. Before a
working order is replaced at a lower credit only ``money_to_replace``: the order still holds its
place and its own money. Each answers "go", "wait" or "no" with the reason in plain words.
Anything missing, unreadable or unknown is "wait", never "go". Nothing here says "no" by
itself: ``last_word`` turns a "wait" into a "no" when the time to enter has run out.

"Main" is the ``qqq_credit_spread`` strategy. It saves its day before it sends anything, so the
saved day decides here, not the clock: a slow start can push its first order past its limit. It
saves that day before it reads the account's funds, so a slow read shows as "pending", never as a
missing day."""
from __future__ import annotations

import math
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime

from app.strategies.qqq_range_edge import rule

GO, WAIT, NO = "go", "wait", "no"
WORST = 100.08                  # dollars one spread can lose. The whole $1 width, because main's
#                                 limit, and so its credit, can still move while it is entering;
#                                 and the fees to open it, $0.04 for each of its two contracts.

# Every status a QQQ day can have (qqq_credit_spread.store). One that isn't here is "wait".
_SENT = frozenset({"entering", "open", "closing", "closed", "expiry_pending", "settled",
                   "shares_open", "error"})
NOT_SENT = frozenset({"skipped", "missed", "failed"})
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

def spread_count(value) -> int | None:
    """A saved number of spreads, or None when it isn't one."""
    ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return int(value) if ok and value >= 0 and value == int(value) else None


@dataclass(frozen=True)
class Main:
    """The main spread's day, read just before asking."""
    status: str | None              # of its saved day; None when it has none
    data: Mapping
    running: bool                   # its worker is
    start_by: datetime              # it may begin until then (10:30 plus its grace)

    @property
    def signal(self) -> Mapping | None:
        """Its own of today. One saved on a day it never began isn't: that day was never worked out
        to its end, so range-edge goes by the first hour itself."""
        return None if self.status in ("pending", "missed") else self.data.get("signal")

    def never_starts(self, now: datetime) -> bool:
        """It has sent nothing and won't today. A running worker always saves its day, however
        slowly; one switched on after ``start_by`` saves it as missed. So does one that comes back
        to a "pending" day, stopped before it had begun to wait for prices; a day that had begun
        (``entry_waiting``) is taken up again at any time."""
        begun = self.status is not None and (self.status != "pending" or self.data.get("entry_waiting"))
        return not begun and not self.running and now > self.start_by

    def finished(self, now: datetime) -> bool:
        """Its entry is over: no order of it can fill any more, and none will be sent."""
        if self.status in (None, "pending"):
            return self.never_starts(now)
        return (self.status in NOT_SENT | _SENT - {"entering"}
                and not self.data.get("entry_working") and not self.data.get("unsettled"))

    @property
    def lost(self) -> bool:
        """An entry order it gave up as lost can still land and fill, until the close. Range-edge
        doesn't wait for that, but leaves it its money and its place. What can't be read counts as
        such an order."""
        return bool(self.data.get("lost"))

    def uses(self, now: datetime) -> int | None:
        """How many spreads of the limit for both are main's today; None when that isn't known.
        A lost order found filled later (``late_filled``, when something looks for it) counts with
        what it filled."""
        ended = self.status in NOT_SENT or self.never_starts(now)
        if ended and not self.lost:
            late = self.data.get("late_filled", 0)
            if (filled := spread_count(late)) is not None:
                return filled
        return spread_count(self.data.get("sized_qty"))

    def unfilled(self, now: datetime) -> int | None:
        """How many of its spreads can still need money, or None when that isn't known. Its day
        can be saved late, but only ever shows too few filled. When its worker isn't running,
        nothing keeps the day up to date, so an unfinished entry counts in full."""
        filled = spread_count(self.data.get("entry_quantity", 0))
        if self.finished(now):
            if not self.lost:
                return 0
            # What it holds has used up its money already: the order can have landed right then.
            size = spread_count(self.data.get("sized_qty"))
            return None if size is None or filled is None else max(0, size - filled)
        wanted = self.data.get("entry_target")          # there once an entry is booked in parts
        size = spread_count(self.data.get("sized_qty") if wanted is None else wanted)
        if not size or self.status not in _SENT | {"pending"}:
            return None
        if self.status in ("pending", "entering") or not self.running:
            return size
        return None if filled is None else max(0, size - filled)


# --- the four questions -----------------------------------------------------------------------

def strikes(day: date, now: datetime, main: Main, own: Mapping | None = None) -> Pick:
    """Range-edge's strikes, once main's can't change any more. A signal saved on a "pending"
    day can: after a restart that day works it out again. ``own``: main's signal as range-edge
    works it out, used only when main's day ended without one or will never begin."""
    def wait(reason: str) -> Pick:
        return Pick(Answer(WAIT, reason))
    status = main.status
    if status == "pending" and not main.never_starts(now):
        return wait("the main spread hasn't started its entry, so its strikes can still change")
    if status is None and not main.never_starts(now):
        return wait("the main spread hasn't begun its day yet")
    if status not in _SENT | NOT_SENT | {None, "pending"}:
        return wait(f"the main spread's day has a status this version doesn't know ({status})")
    signal, worked_out = main.signal, False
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


def may_start(now: datetime, main: Main, *, start: datetime, xsp: str | None) -> Answer:
    """Main goes first: range-edge starts when main's entry is over, or at ``start`` (10:31).
    An XSP entry goes first too, for as long as it takes. ``xsp``: today's status, None without
    a day."""
    if xsp is not None and xsp not in _XSP_DONE:
        why = "" if xsp in _XSP_ENTERING else f" (it has a status this version doesn't know: {xsp})"
        return Answer(WAIT, f"the XSP fly's entry isn't finished{why}")
    if not main.finished(now) and now < start:
        return Answer(WAIT, "the main spread goes first")
    return Answer(GO, "its turn")


def money(buying_power: float | None, spreads: int, unfilled: int | None) -> Answer:
    """Enough for range-edge's own worst loss and main's, for every spread main hasn't recorded
    as filled (``Main.unfilled``). ``buying_power``: Alpaca's options buying power."""
    if spreads < 1:
        raise ValueError("range-edge has no size")
    if unfilled is None:
        return Answer(WAIT, "it isn't known how much money the main spread still needs")
    ok = isinstance(buying_power, int | float) and not isinstance(buying_power, bool)
    if not ok or not math.isfinite(buying_power):
        return Answer(WAIT, "Alpaca's buying power can't be read")
    need = WORST * (spreads + unfilled)
    if buying_power < need:
        rest = f", ${WORST * unfilled:,.2f} of it for the main spread" if unfilled else ""
        return Answer(WAIT, f"not enough buying power: it needs ${need:,.2f}{rest}")
    return Answer(GO, "enough buying power")


def money_to_replace(buying_power: float | None, more: float, unfilled: int | None) -> Answer:
    """A working order at a lower credit ties up ``more`` dollars than the one it replaces, whose
    own money stays set aside. That, and main's worst loss, must be free."""
    if not math.isfinite(more) or more < 0:
        raise ValueError("a replacement can't need less than nothing more")
    if unfilled == 0 and more == 0:
        return Answer(GO, "it needs no more money")
    if unfilled is None:
        return Answer(WAIT, "it isn't known how much money the main spread still needs")
    ok = isinstance(buying_power, int | float) and not isinstance(buying_power, bool)
    if not ok or not math.isfinite(buying_power):
        return Answer(WAIT, "Alpaca's buying power can't be read")
    need = round(WORST * unfilled + more, 2)
    if buying_power < need:
        return Answer(WAIT, f"not enough buying power for a lower credit: it needs ${need:,.2f}")
    return Answer(GO, "enough buying power")


def _name(symbol) -> str:
    return str(symbol or "").replace(" ", "").upper()


def _working(orders: Iterable[Mapping], own_ids: Container[str] = ()) -> set[str]:
    """Every contract named by somebody else's order, or a leg of one, that can still fill. An
    order without a status counts."""
    out: set[str] = set()
    for o in orders:
        if o.get("id") in own_ids or o.get("client_order_id") in own_ids:
            continue
        if str(o.get("status") or "").lower() not in _ORDER_OVER:
            out.add(_name(o.get("symbol")))
            out |= {_name(leg.get("symbol")) for leg in o.get("legs") or []}
    return out


def account(contracts: Iterable[str], positions: Mapping[str, Mapping] | None,
            orders: Iterable[Mapping] | None, own_ids: Container[str] = (),
            own_held: Mapping[str, int] | None = None) -> Answer:
    """Nobody else holds or is trading range-edge's two contracts: a shared contract would leave
    no way to tell whose fill is whose. The whole account, not only the app's own orders.
    ``positions`` as ``ledger.account_positions`` gives them, ``orders`` as Alpaca does; None
    when they couldn't be read in full. ``own_ids``: range-edge's own orders today, Alpaca's ids or
    client ids; ``own_held``: its own fills, signed, by contract. Right after a fill Alpaca's
    positions can be behind for a few seconds, and this then waits."""
    mine = {_name(c) for c in contracts}
    if len(mine) != 2 or "" in mine:
        raise ValueError("range-edge trades exactly two contracts")
    if positions is None or orders is None:
        return Answer(WAIT, "the account's positions and orders can't be read", alert=True)
    own = {_name(s): q for s, q in (own_held or {}).items()}
    held = {_name(s): p.get("qty") for s, p in positions.items()}
    if odd := sorted(c for c in mine if held.get(c, 0) != own.get(c, 0)):
        if any(own.get(c, 0) for c in mine):
            return Answer(WAIT, f"the account doesn't hold what range-edge has filled itself "
                                f"({', '.join(odd)})", alert=True)
        return Answer(WAIT, f"the account already holds {', '.join(odd)}", alert=True)
    if busy := mine & _working(orders, own_ids):
        return Answer(WAIT, f"the account has a working order on {', '.join(sorted(busy))}", alert=True)
    return Answer(GO, "nobody else has its contracts")
