"""App-owned option legs and their live dollar P&L for the Strategies home page."""
from __future__ import annotations

import asyncio
import math
import re
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import or_, select

from app.broker.alpaca_client import occ_unpadded
from app.broker.orders import parse_occ
from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord, IronFlySession
from app.marketdata.facade import option_nbbo, symbol_nbbo
from app.qqq_keys import QQQ_KEYS
from app.services.market import regular_session_close
from app.services.strategy_summary import ET, et_date, session_pnl
from app.strategies.qqq_credit_spread.feed import MAX_QUOTE_AGE
from app.strategies.iron_fly.logic import leg_gross_pnl, mid, option_premium_cash, quote_valid
from app.strategies.iron_fly.store import FLY_KEYS


def positions_as_of() -> datetime:
    return datetime.now(ET)


def is_expired_option(symbol: str, as_of: datetime) -> bool:
    """Display cutoff only. Broker settlement and the trade ledger have their own lifecycle."""
    try:
        if symbol.startswith("."):  # Older fly sessions can hold a streamer symbol.
            match = re.fullmatch(r"\.[A-Z]+(\d{6})[CP]\d+(?:\.\d+)?", symbol)
            if not match:
                return False
            expiry = date.fromisoformat("20" + match[1])
        else:
            contract = parse_occ(symbol)
            if contract is None:
                return False
            expiry = contract[1]
    except ValueError:
        return False
    today = as_of.astimezone(ET).date()
    if expiry != today:
        return expiry < today
    close = regular_session_close(expiry)
    return close is not None and as_of >= close


def is_share(symbol: str) -> bool:
    """Shares delivered by an exercise or assignment (SPY, QQQ), not an option in either spelling:
    a share has its own quote, counts once and not times 100, and is never worth $0 for lack of one."""
    return re.fullmatch(r"[A-Z]+", symbol) is not None


async def _marks(symbols) -> dict[str, float]:
    async def read(symbol):
        contract = parse_occ(symbol)
        if contract:
            root, expiry, right, strike = contract
            quotes = await option_nbbo(root, expiry, strike, right, max_age=MAX_QUOTE_AGE)
        elif is_share(symbol):
            quotes = await symbol_nbbo(symbol, max_age=MAX_QUOTE_AGE)
        else:
            return None
        if quotes and quote_valid(*quotes) and all(math.isfinite(v) for v in quotes):
            return round(mid(*quotes), 4)
        return None

    symbols = sorted(set(symbols))
    prices = await asyncio.gather(*(read(s) for s in symbols), return_exceptions=True)
    return {s: p for s, p in zip(symbols, prices) if isinstance(p, float)}


def _position(symbol, side, quantity, entry_price) -> dict:
    return {"symbol": occ_unpadded(symbol), "side": side,
            "quantity": quantity, "entry_price": entry_price}


def _timestamp(value) -> datetime | None:
    if not value:
        return None
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _closed(symbol, side, qty, entry, exit_price, pnl, when) -> dict:
    stamp = _timestamp(when)
    return {**_position(symbol, side, qty, entry), "exit_price": exit_price,
            "realized_pnl": pnl, "exit_time": stamp.isoformat() if stamp else None}


def _spread_closes(closed: dict, trades, spread: QqqSpreadSession) -> None:
    # Partial exits shrink the ledger quantity and accumulate P&L. On the final
    # exit the ledger retains only the last tranche's quantity and exit price.
    data = spread.data
    initial = data.get("entry_quantity") or (data.get("entry_order") or {}).get("filled")
    ids = set((data.get("trade_ids") or {}).values())
    for trade in trades:
        if trade.id not in ids:
            continue
        finished = trade.status == "closed"
        if not finished and trade.pnl is None:
            continue
        side = "short" if trade.side == "sell" else "long"
        qty = initial
        if not finished and initial:
            qty = initial - trade.quantity
        if qty is not None and qty <= 0:
            continue
        pnl = trade.pnl
        price = trade.exit_price
        if finished and not initial:
            # A recovered legacy entry may lack a recorded initial size. Its
            # last tranche is usable if the booked P&L agrees with that fill.
            if pnl is None or (price is not None and trade.entry_price is not None
                               and round(leg_gross_pnl(trade.side.upper(), trade.entry_price,
                                                       price, trade.quantity), 2) == pnl):
                qty = trade.quantity
            else:
                price = None
        if finished and trade.exit_price is None:
            pnl = None  # an unpriced final exit can leave the earlier tranche's P&L
        elif pnl is not None and qty and trade.entry_price is not None:
            direction = -1 if side == "short" else 1
            price = round(trade.entry_price + direction * pnl / (qty * 100), 4)
        closed[trade.id] = _closed(trade.symbol, side, qty, trade.entry_price,
                                   price, pnl, trade.exit_time)


def _spread_consistency(trades, spread: QqqSpreadSession) -> dict:
    """Warn (numbers unchanged) when a leg of today's spread has more than one open
    local record, e.g. duplicates written by a second backend on the same database.

    One record per leg is normal, even when an uneven partial close leaves the legs at
    different quantities (the session's open_qty is then the smaller one), so the
    record count, not the quantity, is what flags a duplicate."""
    data = spread.data or {}
    open_qty = data.get("open_qty")
    ids = set((data.get("trade_ids") or {}).values())
    symbols = {t.symbol for t in trades if t.id in ids}
    if not symbols:
        return {}
    held: dict[str, float] = {}
    count: dict[str, int] = {}
    for t in trades:
        if t.status == "open" and t.symbol in symbols:
            held[t.symbol] = held.get(t.symbol, 0) + (t.quantity or 0)
            count[t.symbol] = count.get(t.symbol, 0) + 1
    dup = {sym for sym, n in count.items() if n > 1}
    if not dup:
        return {}
    detail = ", ".join(f"{occ_unpadded(sym)} {count[sym]} records, {held[sym]:g} total"
                       for sym in sorted(dup))
    session = (f" vs the session's open quantity {open_qty:g}"
               if isinstance(open_qty, (int, float)) else "")
    return {"inconsistent": True,
            "inconsistent_reason": f"more than one open record per leg ({detail}){session}; "
                                   "check for duplicate trade records"}


def _fly_exit_pnl(leg, entries, exits, quantity, price, total_fees):
    if leg.get("entry_price") is None or price is None:
        return None
    gross = leg_gross_pnl(leg["action"], leg["entry_price"], price, quantity)
    if not total_fees:
        return round(gross, 2)
    entered = sum(f["qty"] for f in entries)
    if not entered or any(f.get("fee") is None for f in entries + exits):
        return None
    fees = sum(f["fee"] for f in entries) * quantity / entered + sum(f["fee"] for f in exits)
    return round(gross - fees, 2)


def _fly_closes(closed: dict, fly: IronFlySession, today: date) -> None:
    proof = (fly.reconciliation or {}).get("expiry") or {}
    confirmed = proof.get("legs", {}) if proof.get("status") == "confirmed" else {}
    for leg in fly.legs:
        trade_id = leg.get("trade_id")
        key = trade_id or (fly.id, leg["role"])
        entry = leg.get("entry_price")
        side = "short" if leg["action"] == "SELL" else "long"
        fills = [f for f in fly.fills if f["role"] == leg["role"]]
        entries = [f for f in fills if f["kind"] == "entry"]
        symbol = leg.get("occ") or leg["symbol"]
        events = confirmed.get(leg["role"], {}).get("events", [])
        if events:
            # Lifecycle outcomes and actual intraday buybacks can retire different
            # contracts on the same leg. A broker delivery has no option fill price.
            closed.pop(key, None)
            if (fly.expiry or fly.session_date) == today:
                for event in events:
                    expired = event["type"] == "OPEXP"
                    qty = event["quantity"]
                    price = 0.0 if expired else None
                    pnl = _fly_exit_pnl(leg, entries, [], qty, price, fly.fees)
                    row = _closed(symbol, side, qty, entry, price, pnl, fly.close_time)
                    row["outcome"] = {"OPEXP": "Expired", "OPASN": "Assigned",
                                      "OPEXC": "Exercised", "OPXRC": "Exercised"}[event["type"]]
                    closed[(key, event["type"], event["id"])] = row
        ledger = closed.get(key)
        if ledger and ledger["exit_price"] is None:
            continue  # includes any fills before an unpriced external close
        exits = [f for f in fills if f["kind"] != "entry"
                 and (et_date(_timestamp(f.get("ts"))) or fly.session_date) == today]
        if exits:
            qty = sum(f["qty"] for f in exits)
            if not qty:
                continue
            price = (sum(f["price"] * f["qty"] for f in exits) / qty
                     if all(f.get("price") is not None for f in exits) else None)
            pnl = _fly_exit_pnl(leg, entries, exits, qty, price, fly.fees)
            if pnl is None and ledger and ledger["quantity"] == qty:
                pnl = ledger["realized_pnl"]
            when = max((_timestamp(f["ts"]) for f in exits if f.get("ts")), default=None)
        else:
            # Older session rows may retain only the leg's weighted exit. A
            # completed ledger row already contains its final net P&L and time.
            qty = leg.get("exit_qty") or 0
            when = _timestamp(leg.get("exit_time"))
            if events or ledger or not qty or (et_date(when) or fly.session_date) != today:
                continue
            price, pnl = leg.get("exit_price"), leg.get("pnl")
            if pnl is None and entry is not None and price is not None and not fly.fees:
                pnl = round(leg_gross_pnl(leg["action"], entry, price, qty), 2)
        closed[key] = _closed(symbol, side, qty, entry,
                              round(price, 4) if price is not None else None, pnl, when)


def _fly_realized(fly: IronFlySession, stock: TradeRecord | None = None) -> float | None:
    if fly.status == "killed" or any(l.get("exit_reason") == "kill_switch" for l in fly.legs):
        return None
    if fly.realized_pnl is not None:
        return fly.realized_pnl
    if fly.status == "shares_open" and stock is not None and stock.entry_price is not None:
        proof = fly.reconciliation["expiry"]
        # Express the delivered shares at their booked strike basis. Their mark-to-market
        # gain on the remaining quantity is reported separately in open P&L.
        return round(option_premium_cash(fly.fills) - fly.fees + proof["cash"] +
                     proof["shares"] * stock.entry_price + (stock.pnl or 0), 2)
    if fly.status in ("error", "shares_open"):
        return None
    if fly.status == "expiry_pending" and (fly.reconciliation or {}).get("interrupted_entry"):
        return None
    # A pending expiration has no exit price yet. Actual exits and incurred fees
    # still contribute to today's booked P&L while the remaining legs settle.
    realized = fly.extra_pnl - fly.fees
    for leg in fly.legs:
        exited = leg.get("exit_qty") or 0
        if exited:
            if leg.get("entry_price") is None or leg.get("exit_price") is None:
                return None
            realized += leg_gross_pnl(leg["action"], leg["entry_price"], leg["exit_price"], exited)
    return round(realized, 2)


def _apply_fly_fills(open_legs: dict, fly: IronFlySession) -> None:
    # Fly trade records retain the original size until the final close. The
    # session also captures fills during entry, before a trade record exists.
    for index, leg in enumerate(fly.legs):
        remaining = (leg.get("qty") or 0) - (leg.get("exit_qty") or 0) - (leg.get("expiry_quantity") or 0)
        trade_id = leg.get("trade_id")
        if trade_id in open_legs:
            if remaining > 0:
                open_legs[trade_id]["quantity"] = remaining
            else:
                del open_legs[trade_id]
        elif not trade_id and remaining > 0 and fly.status in ("entering", "open", "error", "expiry_pending"):
            open_legs[(fly.id, index)] = _position(
                leg.get("occ") or leg["symbol"], "short" if leg["action"] == "SELL" else "long",
                remaining, leg.get("entry_price"))


def _stock_closes(closed: dict, stock: TradeRecord, fills: list[dict], today: date) -> float | None:
    # The aggregate stock record can span multiple trading days. Only show this day's exits.
    closed.pop(stock.id, None)
    total = 0.0
    for fill in fills:
        when = _timestamp(fill["time"])
        if et_date(when) != today:
            continue
        side = "long" if stock.side == "buy" else "short"
        qty, price = fill["quantity"], fill["price"]
        pnl = (round(leg_gross_pnl(stock.side.upper(), stock.entry_price, price, qty, 1), 2)
               if stock.entry_price is not None else None)
        closed[(stock.id, fill["order_id"])] = _closed(stock.symbol, side, qty, stock.entry_price,
                                                      price, pnl, when)
        total = round(total + pnl, 2) if total is not None and pnl is not None else None
    return total


async def holdings(strat, today: date) -> dict:
    """Today's recorded positions, exits and booked P&L, without fetching quotes."""
    start = datetime.combine(today, time.min, ET)
    tomorrow = start + timedelta(days=1)
    async with session_scope() as db:
        trades = (await db.scalars(select(TradeRecord).where(
            TradeRecord.strategy_key == strat.key,
            or_(TradeRecord.status == "open",
                (TradeRecord.exit_time >= start.astimezone(timezone.utc)) &
                (TradeRecord.exit_time < tomorrow.astimezone(timezone.utc)))
        ).order_by(TradeRecord.id))).all()
        open_legs = {t.id: _position(t.symbol, "short" if t.side == "sell" else "long",
                                     t.quantity, t.entry_price)
                     for t in trades if t.status == "open"}
        closed = {t.id: _closed(t.symbol, "short" if t.side == "sell" else "long",
                                t.quantity, t.entry_price, t.exit_price,
                                t.pnl if t.exit_price is not None else None, t.exit_time)
                  for t in trades if t.status == "closed"}
        snapshot = {}
        included_in_session_total = set()
        realized = session_pnl(trades, today)
        if strat.key in QQQ_KEYS:
            spread = await db.scalar(select(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == strat.key, QqqSpreadSession.session_date == today))
            # The runner books the two legs after the entry order settles.
            if spread and spread.status == "entering" and not open_legs:
                open_legs = None
            if spread and (spread.realized_pnl is not None or spread.status in ("closed", "error")):
                realized = spread.realized_pnl
            # Held to expiry at max loss: realized_pnl is that loss, booked provisionally
            # until the broker's exercise/assignment is booked (the legs stay open).
            if (spread and spread.status == "expiry_pending"
                    and (spread.data or {}).get("provisional_pnl")):
                snapshot["pnl_status"] = "provisional"
            if spread and (spread.data or {}).get("hand_close"):
                snapshot["closed_outside"] = True
            if spread:
                _spread_closes(closed, trades, spread)
                snapshot.update(_spread_consistency(trades, spread))
        elif strat.key in FLY_KEYS:
            # SPY and XSP flies: session fills and closes (incl. unwind P&L and fees). Only
            # SPY can have delivered shares (an XSP fly never has a SPY stock record).
            stock_trades = {t.id: t for t in trades if t.symbol == "SPY"}
            prior_stock_pnl = 0.0
            current = None
            flies = (await db.scalars(select(IronFlySession).where(
                IronFlySession.strategy_key == strat.key,
                or_(IronFlySession.session_date == today,
                    (IronFlySession.closed_time >= start.astimezone(timezone.utc)) &
                    (IronFlySession.closed_time < tomorrow.astimezone(timezone.utc)),
                    IronFlySession.status.in_(("entering", "open", "error", "expiry_pending", "shares_open")))
            ).order_by(IronFlySession.session_date))).all()
            for fly in flies:
                if fly.session_date == today:
                    current = fly
                _apply_fly_fills(open_legs, fly)
                _fly_closes(closed, fly, today)
                evidence = (fly.reconciliation or {}).get("expiry") or {}
                stock = stock_trades.get(evidence.get("stock_trade_id"))
                if stock and evidence.get("stock_fills"):
                    stock_pnl = _stock_closes(closed, stock, evidence["stock_fills"], today)
                    if fly.session_date != today:
                        # session_pnl already includes a stock record closed today at its weighted price.
                        realized -= session_pnl([stock], today)
                        prior_stock_pnl = (prior_stock_pnl + stock_pnl
                                           if prior_stock_pnl is not None and stock_pnl is not None else None)
                if fly.status in ("expiry_pending", "shares_open"):
                    snapshot["expiry"] = {"status": fly.status, "date": fly.session_date.isoformat(),
                                          "shares": evidence.get("shares"),
                                          "review_required": evidence.get("status") == "ambiguous"}
            if current is not None:
                proof = (current.reconciliation or {}).get("expiry") or {}
                stock = stock_trades.get(proof.get("stock_trade_id"))
                realized = _fly_realized(current, stock)
                if stock and current.status == "settled" and realized is not None:
                    included_in_session_total.update((stock.id, f["order_id"]) for f in proof.get("stock_fills", []))
            realized = (round(realized + prior_stock_pnl, 2)
                        if realized is not None and prior_stock_pnl is not None else None)

    from app.services.unpriced import (is_unpriced, position_of, unbooked_closes, unsettled_days,
                                       unknown_positions)
    async with session_scope() as db:       # the day's legs, also those closed on another day
        legs = (await db.scalars(select(TradeRecord).where(
            TradeRecord.strategy_key == strat.key, TradeRecord.status == "closed"))).all()
    unknown = unknown_positions(legs)
    for t in legs:
        if is_unpriced(t) and t.id in closed:
            closed[t.id].update(price_unknown=True, exit_price=None, realized_pnl=None)
    # Positions with an unpriced leg among today's exits (a leg may have closed earlier).
    left = {position_of(t) for t in legs if t.id in closed} & unknown
    left |= {p for p in unknown if p == (strat.key, today)}
    if (gone := (await unbooked_closes(strat.key)).get(today)) is not None:
        # Closed at Alpaca, not booked yet: no result, and only what is still held is shown.
        left.add((strat.key, today))
        snapshot.update(closed_outside=True, closed_outside_booked=False)
        for tid, p in list((open_legs or {}).items()):
            p["quantity"] -= min(gone.get(p["side"], 0), p["quantity"])
            if p["quantity"] <= 0:
                del open_legs[tid]
    if today in await unsettled_days(strat.key, today):
        left.add((strat.key, today))                  # its result comes with the broker's booking
    unpriced_exit = bool(left) or any(p["realized_pnl"] is None and not p.get("outcome") and k not in included_in_session_total
                        for k, p in closed.items())
    return {**snapshot, "positions": list(open_legs.values()) if open_legs is not None else None,
            "closed_positions": list(closed.values()), "unpriced_count": len(left),
            "realized_pnl": None if unpriced_exit else realized}


def tracked(strategies) -> list:
    """Strategies whose holdings this app records: ready and run in-app. An archived
    managed-exit strategy (the archived SPY fly) stays tracked: it still finishes its
    leftover sessions (expiry, delivered shares), and those must stay visible."""
    return [s for s in strategies if s.ready and not s.external_runner
            and (not s.archived or s.managed_exit)]


def settlement_pending(snapshot: dict | None) -> bool:
    """True while P&L excludes contracts whose expiration outcome is not yet confirmed."""
    if not snapshot:
        return False
    return bool(snapshot.get("expiry_unconfirmed")
                or (snapshot.get("expiry") or {}).get("status") == "expiry_pending")


def holding_counts(snapshot: dict | None) -> dict:
    """Leg counts from one holdings snapshot. The directory and the Positions ledger
    both read these, so a four-leg fly counts as four in each."""
    positions = (snapshot or {}).get("positions")
    closed = (snapshot or {}).get("closed_positions")
    return {"open_legs": len(positions) if positions is not None else None,
            "closed_today": len(closed) if closed is not None else None,
            "pending_settlement": settlement_pending(snapshot)}


def apply_display_cutoff(snapshot: dict, as_of: datetime) -> dict:
    """Newest exits first, and options past their session close leave the open list
    (flagging ``expiry_unconfirmed``). Shared by the ledger and the directory."""
    snapshot["closed_positions"].sort(key=lambda leg: (_timestamp(leg["exit_time"]).timestamp()
                                      if leg["exit_time"] else float("-inf")), reverse=True)
    positions = snapshot["positions"]
    if positions is None:
        return snapshot
    active = [p for p in positions if not is_expired_option(p["symbol"], as_of)]
    if len(active) < len(positions):
        snapshot["expiry_unconfirmed"] = True
    snapshot["positions"] = active
    return snapshot


async def tracked_holdings(strat, as_of: datetime) -> dict:
    """The holdings snapshot as Positions shows it, without fetching quotes."""
    return apply_display_cutoff(await holdings(strat, as_of.date()), as_of)


# Last good mark per symbol, kept for the ET session it was read in. An unquoted leg is
# valued at it so one missing quote doesn't blank the open P&L (see live_positions).
_last_marks: dict[str, tuple[date, float]] = {}


def _remember_marks(marks: dict[str, float], day: date) -> None:
    for symbol, mark in marks.items():
        _last_marks[symbol] = (day, mark)


def _last_mark(symbol: str, day: date) -> float | None:
    seen = _last_marks.get(symbol)
    return seen[1] if seen and seen[0] == day else None


# An unquoted SHORT option with no last mark today is valued at $0 only when it is this
# far out of the money (fraction of the underlying's spot): a far-OTM option with a stub
# or zero bid is worth about nothing. Nearer the money (or spot unknown) it stays unknown:
# the cost to buy back a short has no bound.
SHORT_FAR_OTM_FRACTION = 0.01


async def _spot(root: str) -> float | None:
    """The underlying's current price for the far-OTM test, or None (never raises)."""
    from app.marketdata import facade
    from app.services.market import CASH_INDICES
    try:
        q = await (facade.index_quote(root) if root in CASH_INDICES else facade.stock_quote(root))
        price = (q or {}).get("price")
        price = float(price) if price is not None else None
        return price if price is not None and math.isfinite(price) and price > 0 else None
    except Exception:  # noqa: BLE001 - display only: unknown stays unknown
        return None


def _far_otm(symbol: str, spot: float | None) -> bool:
    contract = parse_occ(symbol)
    if not contract or spot is None:
        return False
    _root, _expiry, right, strike = contract
    margin = SHORT_FAR_OTM_FRACTION * spot
    distance = (strike - spot) if right == "C" else (spot - strike)
    return distance >= margin


async def live_positions(strat, as_of: datetime) -> dict:
    """Every tracked leg with its current mark, unrealized and realized P&L.

    A leg without a usable quote is valued at its last mark this session; failing that,
    a LONG option at $0 (its floor) and a SHORT option at $0 only when it is far out of
    the money (``SHORT_FAR_OTM_FRACTION`` of the underlying's spot beyond its strike).
    Either way the leg and the total are ``approximate`` with the reason, and the leg's
    ``mark`` stays null. A SHORT option near or in the money with no quote and no last
    mark leaves the open P&L unknown (null): the cost to buy it back has no bound. Shares
    with no quote and no last mark stay unknown too ($0 is no floor for shares)."""
    snapshot = await tracked_holdings(strat, as_of)
    active = snapshot["positions"]
    if active is None:
        return {**snapshot, "unrealized_pnl": None, "approximate": False}
    marks = await _marks(p["symbol"] for p in active)
    day = as_of.astimezone(ET).date()
    _remember_marks(marks, day)
    estimated = []
    spots: dict[str, float | None] = {}          # read only for an unquoted short
    for position in active:
        symbol = position["symbol"]
        mark = marks.get(symbol)
        entry = position["entry_price"]
        action = "SELL" if position["side"] == "short" else "BUY"
        multiplier = 1 if is_share(symbol) else 100
        value = mark
        if mark is None and entry is not None:
            last = _last_mark(symbol, day)
            why = None
            if last is not None:
                value, why = last, f"{symbol} at its last mark {last:.2f}"
            elif multiplier == 100 and position["side"] == "long":
                value, why = 0.0, f"{symbol} at $0"
            elif multiplier == 100 and position["side"] == "short":
                root = (parse_occ(symbol) or ("",))[0]
                if root not in spots:
                    spots[root] = await _spot(root)
                if _far_otm(symbol, spots[root]):
                    value, why = 0.0, f"{symbol} at $0 (far out of the money, spot {spots[root]:.2f})"
            if value is not None:
                position.update(approximate=True, estimated_mark=value)
                estimated.append(why)
        position.update(mark=mark, unrealized_pnl=(
            round(leg_gross_pnl(action, entry, value, position["quantity"], multiplier), 2)
            if value is not None and entry is not None else None))
    pnls = [p["unrealized_pnl"] for p in active]
    total = None if None in pnls else round(sum(pnls), 2)
    out = {**snapshot, "unrealized_pnl": total, "approximate": bool(estimated) and total is not None}
    if out["approximate"]:
        out["approximate_reason"] = ("No current quote for leg(s) " + "; ".join(estimated)
                                     + "; open P&L is approximate")
    return out
