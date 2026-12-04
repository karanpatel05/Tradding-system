"""Read-only Alpaca paper evidence for the physical expiration of a strategy's ETF options.

Paper activities can arrive the day after balances change. A missing position
alone does not identify an expiration, an assignment, or a risk liquidation.

The SPY iron fly (``reconcile_spy_expiry``) and the in-app QQQ spread share this code;
the underlying and the owning strategy's order-tag prefix are explicit parameters.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.broker import alpaca_client as ac
from app.broker.orders import parse_occ

_EXERCISE = {"OPEXC", "OPXRC"}
_DELIVERY = _EXERCISE | {"OPASN"}
_POSTED = {"executed", "correct"}  # 'correct' is an executed broker correction
_ET = ZoneInfo("America/New_York")


class Pending(Exception):
    """Evidence may still be publishing."""


class Ambiguous(Exception):
    """Conflicting evidence requires broker reconciliation."""


def _number(value, field: str) -> Decimal:
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise Ambiguous(f"Missing or invalid broker {field}") from exc
    if not n.is_finite():
        raise Ambiguous(f"Invalid broker {field}")
    return n


def _count(value) -> int:
    n = _number(value, "quantity")
    if n != int(n):
        raise Ambiguous("Fractional option or delivery quantity")
    return int(n)


def _business_date(row: dict) -> date:
    # The NTA's date is a business date. The reference also permits an ISO
    # timestamp; midnight UTC still denotes that business date.
    return datetime.fromisoformat(row["date"]).date()


async def _activities(after: datetime, until: datetime) -> list[dict]:
    # The API filters creation time. Its NTA 'date' is the effective date.
    # Keep a fixed upper bound while paging and preserve IDs shared across types.
    params = {"after": after.isoformat(), "until": until.isoformat(),
              "direction": "asc", "page_size": 100}
    activities = {}
    cursors = set()
    for _ in range(1000):
        page = await ac.request("GET", "/v2/account/activities", params=params)
        if not isinstance(page, list):
            raise Pending("Account activities unavailable")
        for item in page:
            key = item.get("activity_type"), item.get("id")
            if not all(key) or key in activities and activities[key] != item:
                raise Ambiguous("Account activity identity is missing or conflicts")
            activities[key] = item
        if len(page) < 100:
            return list(activities.values())
        cursor = page[-1]["id"]
        if cursor in cursors:
            break
        cursors.add(cursor)
        params["page_token"] = cursor
    raise Pending("Incomplete account activity pagination")


def _session_legs(session: dict, day: date, *, underlying: str = "SPY") -> dict:
    legs = {}
    roles = set()
    for leg in session["legs"]:
        qty = _count(leg.get("qty", 0)) - _count(leg.get("exit_qty", 0))
        if not qty:
            continue
        symbol = ac.occ_unpadded(leg.get("occ") or "")
        contract = parse_occ(symbol)
        if (not contract or contract[:2] != (underlying, day) or contract[2] != leg["right"]
                or Decimal(str(contract[3])) != _number(leg["strike"], "strike")
                or leg["action"] not in ("BUY", "SELL") or qty < 0 or symbol in legs
                or leg["role"] in roles):
            raise Ambiguous(f"Invalid or duplicate {underlying} session leg")
        legs[symbol] = leg, qty
        roles.add(leg["role"])
    return legs


async def _check_fills(session: dict, legs: dict, activities: list[dict], *,
                       owner: str = "spy_iron_fly") -> bool:
    # Multileg FILLs can name the child order rather than its tagged parent.
    # Tie both to the very order IDs durably recorded for this strategy.
    by_feed_symbol = {leg["symbol"]: sym for sym, (leg, _) in legs.items()}
    expected = Counter()
    verify_basis = session.get("status") == "entering" or (session.get("reconciliation") or {}).get("interrupted_entry")
    recorded_cost = Counter()
    net = Counter()
    broker_ids = set()
    broker_parent = {}
    for f in session["fills"]:
        sym = by_feed_symbol.get(f.get("symbol"))
        if not sym:
            continue
        if f.get("broker"):
            # Alpaca's own expiration risk close, verified by the caller from the
            # order's origin/broker_reason: no strategy tag, so it skips the ownership
            # check below, but its FILL activity must still match it exactly.
            if not f.get("order_id") or f["side"].lower() not in ("buy", "sell"):
                raise Ambiguous(f"Unattributed broker fill for {sym}")
            broker_ids.add(f["order_id"])
            if f.get("parent_id"):
                broker_parent[f["order_id"]] = f["parent_id"]
        side = f["side"].lower()
        qty = _count(f["qty"])
        if not f.get("order_id") or side not in ("buy", "sell") or qty <= 0:
            raise Ambiguous(f"Unattributed session fill for {sym}")
        key = f["order_id"], sym, side
        expected[key] += qty
        if verify_basis:
            price = _number(f.get("price"), "stored execution price")
            if price <= 0:
                raise Ambiguous(f"Unpriced interrupted entry for {sym}")
            recorded_cost[key] += price * qty
        net[sym] += qty if side == "buy" else -qty
    for sym, (leg, qty) in legs.items():
        if net[sym] != (qty if leg["action"] == "BUY" else -qty):
            raise Ambiguous(f"Session order fills disagree with remaining {sym} quantity")

    aliases = {}
    for order_id, sym, _ in expected:
        if order_id in broker_ids:
            aliases[order_id, sym] = order_id
            if order_id in broker_parent:   # a FILL activity may name either id
                aliases[broker_parent[order_id], sym] = order_id
    ids = sorted({order_id for order_id, _, _ in expected} - broker_ids)
    orders = await asyncio.gather(*(ac.request("GET", f"/v2/orders/{quote(i, safe='')}",
                                              params={"nested": "true"}) for i in ids))
    for order_id, order in zip(ids, orders):
        if (not isinstance(order, dict) or order.get("id") != order_id
                or not (order.get("client_order_id") or "").startswith(ac.tag(f"{owner}-"))):
            raise Ambiguous(f"Cannot establish strategy ownership of order {order_id}")
        for part in order.get("legs") or [order]:
            sym = ac.occ_unpadded(part.get("symbol") or "")
            if sym not in legs:
                continue
            side = part.get("side")
            key = order_id, sym, side
            if key not in expected or _count(part.get("filled_qty")) != expected[key]:
                raise Ambiguous(f"Broker order fills disagree with the session for {sym}")
            if verify_basis:
                avg = _number(part.get("filled_avg_price"), "filled average price")
                if avg <= 0 or abs(avg - recorded_cost[key] / expected[key]) > Decimal(".0001"):
                    raise Ambiguous(f"Broker order price disagrees with the interrupted entry for {sym}")
            aliases[part["id"], sym] = aliases[order_id, sym] = order_id

    seen = Counter()
    broker_cost = Counter()
    for row in activities:
        sym = ac.occ_unpadded(row.get("symbol") or "")
        if sym not in legs or row["activity_type"] != "FILL":
            continue
        # Alpaca's FILL activity names an opening short sale "sell_short"; the order leg
        # it fills says "sell". Same fill, so compare them as one side.
        side = "sell" if row.get("side") == "sell_short" else row.get("side")
        key = aliases.get((row.get("order_id"), sym)), sym, side
        if key not in expected:
            raise Ambiguous(f"External or broker-initiated option fill {row['id']} for {sym}")
        if row.get("type") not in (None, "fill", "partial_fill"):
            raise Ambiguous(f"Unrecognized broker fill type for {sym}")
        qty = _count(row.get("qty"))
        if qty <= 0:
            raise Ambiguous(f"Invalid fill quantity for {sym}")
        seen[key] += qty
        if verify_basis:
            price = _number(row.get("price"), "fill activity price")
            if price <= 0:
                raise Ambiguous(f"Unpriced broker activity for {sym}")
            broker_cost[key] += price * qty
        if seen[key] > expected[key]:
            raise Ambiguous(f"Broker trade activity exceeds the recorded fill for {sym}")
    if verify_basis:
        for key, qty in expected.items():
            if seen[key] == qty and abs(broker_cost[key] - recorded_cost[key]) > Decimal(".0001") * qty:
                raise Ambiguous(f"Broker fill prices disagree with the interrupted entry for {key[1]}")
    return seen == expected


def _stock_delivery(option: dict, rows: list[dict], used: set, *,
                    underlying: str = "SPY") -> tuple[dict, int, Decimal]:
    # Alpaca can assign separate IDs to the option NTA and its stock trade.
    # Only match a unique same-day, same-strike, same-direction, same-size
    # delivery, including among other positions in this shared paper account.
    symbol = ac.occ_unpadded(option["symbol"])
    _, _, right, strike = parse_occ(symbol)
    shares = _count(option["qty"]) * (100 if right == "P" else -100)
    cash = -shares * Decimal(str(strike))
    group = option.get("group_id") or None
    trades = [r for r in rows if r["activity_type"] == "OPTRD" and r.get("symbol") == underlying
              and r.get("status") in _POSTED and _business_date(r) == _business_date(option)]
    stock = []
    for trade in trades:
        other_group = trade.get("group_id") or None
        same_id = trade["id"] == option["id"]
        if group != other_group and (not same_id or group and other_group):
            continue
        price = trade.get("price")
        if (trade.get("currency") in (None, "USD")
                and _number(trade.get("qty"), "stock quantity") == shares
                and _number(trade.get("net_amount"), "stock cash") == cash
                and (price is None or _number(price, "stock price") == Decimal(str(strike)))):
            stock.append(trade)
        elif same_id:
            raise Ambiguous(f"Linked {underlying} delivery cash or shares disagree with {symbol}")
    linked = [r for r in stock if r["id"] == option["id"]]
    if linked:
        stock = linked
    else:
        for other in rows:
            if (other is option or other["activity_type"] not in _DELIVERY
                    or other.get("status") not in _POSTED or _business_date(other) != _business_date(option)
                    or group and other.get("group_id") != group):
                continue
            contract = parse_occ(other.get("symbol") or "")
            if contract and contract[0] == underlying and contract[3] == strike:
                other_shares = _count(other["qty"]) * (100 if contract[2] == "P" else -100)
                if other_shares == shares:
                    raise Ambiguous(f"Multiple option events could own the {underlying} delivery for {symbol}")
    if not stock:
        raise Pending(f"Waiting for matching {underlying} stock delivery for {symbol}")
    if len(stock) != 1 or stock[0]["id"] in used:
        raise Ambiguous(f"{underlying} stock delivery for {symbol} is not unique")
    used.add(stock[0]["id"])
    return stock[0], shares, cash


def _match_lifecycle(legs: dict, rows: list[dict], positions: list, day: date, *,
                     underlying: str = "SPY") -> dict:
    # Collect publication gaps while validating every available record. A conflict
    # anywhere in the session must reach the operator even if another leg is delayed.
    gaps = []
    if not isinstance(positions, list):
        gaps.append("Account positions unavailable")
        positions = []
    outcomes = {}
    used_stock = set()
    for symbol, (leg, remaining) in legs.items():
        quantity = shares = 0
        cash = Decimal(0)
        events = []
        for row in rows:
            kind = row["activity_type"]
            if ac.occ_unpadded(row.get("symbol") or "") != symbol or kind == "FILL":
                continue
            if kind not in (_DELIVERY | {"OPEXP"}):
                raise Ambiguous(f"Unrecognized option activity {kind} for {symbol}")
            if row.get("status") == "canceled":
                continue
            if row.get("status") not in _POSTED:
                gaps.append(f"Waiting for confirmed execution status on {symbol} activity")
                continue
            if _business_date(row) != day:
                raise Ambiguous(f"Option activity date disagrees with expiration for {symbol}")
            n = _count(row.get("qty"))
            long = leg["action"] == "BUY"
            if (not n or (n < 0) != long or row.get("currency") not in (None, "USD")
                    or _number(row.get("net_amount"), "option cash") != 0
                    or kind in _EXERCISE and not long or kind == "OPASN" and long):
                raise Ambiguous(f"Option activity cash, side or quantity disagrees for {symbol}")
            event = {"id": row["id"], "type": kind, "date": day.isoformat(),
                     "quantity": abs(n), "shares": 0, "cash": 0.0}
            if row.get("group_id"):
                event["group_id"] = row["group_id"]
            quantity += abs(n)
            if kind in _DELIVERY:
                try:
                    stock, delta, amount = _stock_delivery(row, rows, used_stock, underlying=underlying)
                except Pending as exc:
                    gaps.append(str(exc))
                    continue
                event.update(stock_activity_id=stock["id"], shares=delta, cash=float(amount))
                shares += delta
                cash += amount
            events.append(event)
        if quantity > remaining:
            raise Ambiguous(f"Broker removed more {symbol} contracts than the strategy held")
        if quantity < remaining:
            gaps.append(f"Waiting for broker expiration records for {symbol}")
            continue
        if any(ac.occ_unpadded(p["symbol"]) == symbol and _number(p["qty"], "position quantity") != 0
               for p in positions):
            raise Ambiguous(f"The account still holds {symbol} after the reported expiration")
        outcomes[leg["role"]] = {"quantity": quantity, "shares": shares,
                                 "cash": float(cash), "events": events}
    if gaps:
        raise Pending("; ".join(gaps))
    return {"status": "confirmed", "issues": [], "legs": outcomes,
            "shares": sum(v["shares"] for v in outcomes.values()),
            "cash": round(sum(v["cash"] for v in outcomes.values()), 2)}


async def reconcile_spy_expiry(session: dict, *, now: datetime | None = None) -> dict:
    """Confirm removal of all remaining contracts and return signed stock/cash deliveries.

    A confirmed result can still carry SPY shares. It is not an equity exit or
    evidence of liquidation of those shares. Unconfirmed results book nothing.
    """
    return await reconcile_expiry(session, underlying="SPY", owner="spy_iron_fly", now=now)


async def reconcile_expiry(session: dict, *, underlying: str, owner: str,
                           now: datetime | None = None) -> dict:
    """``reconcile_spy_expiry`` for any physically settled underlying.

    ``session`` carries ``ticker`` (== ``underlying``), ``mode``, ``session_date``,
    ``close_time``, the remaining ``legs`` and the order ``fills`` that opened and
    reduced them; every fill's order must carry the ``tsys-{owner}-`` tag. Only GET
    requests are made. Returns status confirmed, pending or ambiguous; only a
    confirmed result may change state.
    """
    try:
        if (session.get("ticker") != underlying or session.get("mode") != "alpaca_paper"
                or not ac.is_paper_url(ac.base_url())):
            raise Ambiguous(f"{underlying} expiry reconciliation requires the Alpaca paper account")
        day = date.fromisoformat(str(session["session_date"]))
        until = now or datetime.now(timezone.utc)
        close = session.get("close_time")
        if close:
            close = datetime.fromisoformat(str(close))
            if close.tzinfo is None:
                close = close.replace(tzinfo=timezone.utc)  # SQLite stores UTC
        if until.astimezone(_ET).date() < day or (close and until < close):
            raise Pending(f"The {underlying} session has not reached expiration")
        legs = _session_legs(session, day, underlying=underlying)
        if not legs:
            raise Ambiguous("No remaining option contracts to reconcile")
        # Include records stamped at UTC midnight of their business date as well
        # as the delayed paper postings created the next day.
        after = datetime.combine(day, time.min, timezone.utc) - timedelta(seconds=1)
        rows, positions = await asyncio.gather(_activities(after, until),
                                               ac.request("GET", "/v2/positions"))
        fills_complete = await _check_fills(session, legs, rows, owner=owner)
        result = _match_lifecycle(legs, rows, positions, day, underlying=underlying)
        if not fills_complete:
            raise Pending("Waiting for the complete broker option fill record")
        return result
    except (Ambiguous, KeyError, TypeError, ValueError) as exc:
        status, issue = "ambiguous", str(exc)
    except Exception as exc:  # offline, delayed NTAs or an incomplete activities page
        status, issue = "pending", str(exc)
    return {"status": status, "issues": [issue], "legs": {}, "shares": 0, "cash": 0.0}
