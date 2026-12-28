"""A QQQ spread that was closed at Alpaca, not by the app (part H).

The user closes positions at Alpaca. Such an order has no app tag, so the app's own count goes on
showing the spread. This module finds those orders and says whether they explain, leg by leg, what
happened to the day's position. It reads only; booking is a separate step.

The proof is always filled orders. An empty account proves nothing after the close, because
contracts also disappear by expiring. When the orders don't explain everything, the answer is a
reason in plain words and nothing may be booked. Every function takes what it needs, never a
strategy's name from a constant: another strategy's days use the same rules."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import isfinite

from app.broker.alpaca_client import is_app_owned, occ_unpadded
from app.broker.ledger import (FINAL_STATUSES, OPEN_STATUSES, _page_orders, _parse_ts,
                               account_positions, is_broker_expiration_close)

# How far back the account's own trades in the day's contracts are looked for. A contract the user
# traded before the app did can't be told apart from the app's.
LOOK_BACK = timedelta(days=60)


@dataclass
class Fill:
    order_id: str                  # the parent order, as Alpaca lists it
    leg_id: str                    # the leg's own id: what a FILL activity names
    role: str                      # "short" or "long"
    qty: int
    price: float
    at: datetime


@dataclass
class Found:
    """``state``: "none" (nothing was closed by hand), "wait" (an order still works, or can't be
    judged yet), "refused" (``why``: not explained, a person must look) or "closed"."""
    state: str
    why: str = ""
    fills: list[Fill] = field(default_factory=list)

    def qty(self, role: str) -> int:
        return sum(f.qty for f in self.fills if f.role == role)

    def price(self, role: str) -> float | None:
        n = self.qty(role)
        return round(sum(f.qty * f.price for f in self.fills if f.role == role) / n, 4) if n else None


def _parts(order: dict) -> list[dict]:
    return order.get("legs") or [order]


def _whole(value) -> int | None:
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return None
    return int(n) if isfinite(n) and n >= 0 and n == int(n) else None


def judge(orders: list[dict], *, short: str, long: str, opened_at: datetime,
          held: dict[str, int], account: dict[str, int] | None,
          booked: frozenset[str] | set[str] = frozenset()) -> Found:
    """What the account's ``orders`` say about a spread the app opened at ``opened_at``.

    ``held``: the contracts the app still counts, {"short": n, "long": n}, both positive.
    ``account``: the account's signed position in the two contracts ({"short": -n, "long": n}), or
    None once the contracts' last session is over: then it can't confirm anything.
    ``booked``: leg ids an earlier pass booked. They are no longer in ``held``."""
    role_of = {occ_unpadded(short): "short", occ_unpadded(long): "long"}
    closing = {"short": "buy", "long": "sell"}
    fills: list[Fill] = []
    working = False
    for order in orders:
        if is_app_owned(order.get("client_order_id")) or is_broker_expiration_close(order):
            continue                                   # counted elsewhere: never twice
        for part in _parts(order):
            role = role_of.get(occ_unpadded(part.get("symbol") or ""))
            if role is None:
                continue
            status = str(part.get("status") or order.get("status") or "")
            qty = _whole(part.get("filled_qty"))
            if qty is None:
                return Found("refused", f"order {order.get('id')} has an unreadable quantity")
            if status in OPEN_STATUSES or order.get("status") in OPEN_STATUSES:
                working = True                         # it can still fill: judge it when it has ended
                continue
            if qty == 0:
                continue
            if status not in FINAL_STATUSES | {"done_for_day"}:
                working = True
                continue
            leg_id = str(part.get("id") or order.get("id") or "")
            at = _parse_ts(part.get("filled_at") or order.get("filled_at")
                           or part.get("updated_at") or order.get("updated_at"))
            if not leg_id or at is None:
                return Found("refused", f"order {order.get('id')} has no id or fill time")
            if leg_id in booked:
                continue
            if part.get("side") != closing[role] or at <= opened_at:
                return Found("refused", "the account has other trades in the same contracts, so the "
                                        "app's part can't be told apart")
            try:
                price = float(part.get("filled_avg_price"))
            except (TypeError, ValueError):
                price = float("nan")
            if not isfinite(price) or price < 0:
                return Found("refused", f"order {order.get('id')} has a fill without a price")
            fills.append(Fill(str(order.get("id")), leg_id, role, qty, price, at))
    if working:
        return Found("wait", "an order in these contracts is still working", fills)
    if not fills:
        return Found("none")
    found = Found("closed", fills=sorted(fills, key=lambda f: f.at))
    for role in ("short", "long"):
        if found.qty(role) > held[role]:
            return Found("refused", f"{found.qty(role)} {role} contracts were closed at Alpaca, but "
                                    f"the app holds {held[role]}", found.fills)
    if account is not None:
        want = {"short": -(held["short"] - found.qty("short")),
                "long": held["long"] - found.qty("long")}
        if account != want:
            return Found("refused", f"after these closes the account should hold short "
                                    f"{-want['short']} / long {want['long']}, but it holds short "
                                    f"{-account['short']} / long {account['long']}", found.fills)
    return found


async def find(*, short: str, long: str, opened_at: datetime, held: dict[str, int],
               over: bool, booked: frozenset[str] | set[str] = frozenset()) -> Found:
    """Read Alpaca and judge. ``over``: the contracts' last session is over. A failed read raises:
    it never means that nothing was closed. The orders are read before AND after the positions: a
    close that fills in between would otherwise look like a mismatch."""
    after = (opened_at - LOOK_BACK).isoformat()

    async def orders() -> list[dict]:
        return (await _page_orders("all", after=after))[0]

    def key(rows: list[dict]) -> set[tuple]:
        want = {occ_unpadded(short), occ_unpadded(long)}
        return {(p.get("id") or o.get("id"), p.get("status"), str(p.get("filled_qty")))
                for o in rows for p in _parts(o) if occ_unpadded(p.get("symbol") or "") in want}
    first = await orders()
    account = None
    if not over:
        rows = await account_positions()
        account = {role: int((rows.get(occ_unpadded(sym)) or {}).get("qty") or 0)
                   for role, sym in (("short", short), ("long", long))}
        second = await orders()
        if key(first) != key(second):
            return Found("wait", "an order filled during the check")
        first = second
    return judge(first, short=short, long=long, opened_at=opened_at, held=held, account=account,
                 booked=booked)
