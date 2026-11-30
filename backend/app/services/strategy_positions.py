"""App-owned option legs and their live dollar P&L for the Strategies home page."""
from __future__ import annotations

import asyncio
import math
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import or_, select

from app.broker.alpaca_client import occ_unpadded
from app.broker.orders import parse_occ
from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord, XspFlySession
from app.marketdata.facade import option_nbbo
from app.services.strategy_summary import ET, et_date, session_pnl
from app.strategies.qqq_credit_spread.feed import MAX_QUOTE_AGE
from app.strategies.xsp_iron_fly.logic import leg_gross_pnl, mid, quote_valid


async def _marks(symbols) -> dict[str, float]:
    async def read(symbol):
        contract = parse_occ(symbol)
        if contract:
            root, expiry, right, strike = contract
            quotes = await option_nbbo(root, expiry, strike, right, max_age=MAX_QUOTE_AGE)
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


def _fly_closes(closed: dict, fly: XspFlySession, today: date) -> None:
    for leg in fly.legs:
        trade_id = leg.get("trade_id")
        key = trade_id or (fly.id, leg["role"])
        ledger = closed.get(key)
        if ledger and ledger["exit_price"] is None:
            continue  # includes any fills before the unpriced external close
        entry = leg.get("entry_price")
        side = "short" if leg["action"] == "SELL" else "long"
        fills = [f for f in fly.fills if f["role"] == leg["role"]]
        exits = [f for f in fills if f["kind"] != "entry"
                 and (et_date(_timestamp(f.get("ts"))) or fly.session_date) == today]
        if exits:
            qty = sum(f["qty"] for f in exits)
            if not qty:
                continue
            price = (sum(f["price"] * f["qty"] for f in exits) / qty
                     if all(f.get("price") is not None for f in exits) else None)
            entries = [f for f in fills if f["kind"] == "entry"]
            entered = sum(f["qty"] for f in entries)
            pnl = None
            fees = 0 if not fly.fees else None
            if entered and all(f.get("fee") is not None for f in entries + exits):
                fees = sum(f["fee"] for f in entries) * qty / entered + sum(f["fee"] for f in exits)
            if entry is not None and price is not None and fees is not None:
                pnl = round(leg_gross_pnl(leg["action"], entry, price, qty) - fees, 2)
            if pnl is None and ledger and ledger["quantity"] == qty:
                pnl = ledger["realized_pnl"]
            when = max((_timestamp(f["ts"]) for f in exits if f.get("ts")), default=None)
        else:
            # Older session rows may retain only the leg's weighted exit. A
            # completed ledger row already contains its final net P&L and time.
            qty = leg.get("exit_qty") or 0
            when = _timestamp(leg.get("exit_time"))
            if ledger or not qty or (et_date(when) or fly.session_date) != today:
                continue
            price, pnl = leg.get("exit_price"), leg.get("pnl")
            if pnl is None and entry is not None and price is not None and not fly.fees:
                pnl = round(leg_gross_pnl(leg["action"], entry, price, qty), 2)
        closed[key] = _closed(leg.get("occ") or leg["symbol"], side, qty, entry,
                              round(price, 4) if price is not None else None, pnl, when)


def _fly_realized(fly: XspFlySession) -> float | None:
    if fly.status == "killed" or any(l.get("exit_reason") == "kill_switch" for l in fly.legs):
        return None
    if fly.realized_pnl is not None:
        return fly.realized_pnl
    if fly.status == "error":  # unresolved fills or assignment
        return None
    realized = fly.extra_pnl - fly.fees
    for leg in fly.legs:
        exited = leg.get("exit_qty") or 0
        if exited:
            if leg.get("entry_price") is None or leg.get("exit_price") is None:
                return None
            realized += leg_gross_pnl(leg["action"], leg["entry_price"], leg["exit_price"], exited)
    return round(realized, 2)


def _apply_fly_fills(open_legs: dict, fly: XspFlySession) -> None:
    # Fly trade records retain the original size until the final close. The
    # session also captures fills during entry, before a trade record exists.
    for index, leg in enumerate(fly.legs):
        remaining = (leg.get("qty") or 0) - (leg.get("exit_qty") or 0)
        trade_id = leg.get("trade_id")
        if trade_id in open_legs:
            if remaining > 0:
                open_legs[trade_id]["quantity"] = remaining
            else:
                del open_legs[trade_id]
        elif not trade_id and remaining > 0 and fly.status in ("entering", "open", "error"):
            open_legs[(fly.id, index)] = _position(
                leg.get("occ") or leg["symbol"], "short" if leg["action"] == "SELL" else "long",
                remaining, leg.get("entry_price"))


async def _holdings(strat, today: date) -> tuple[list[dict] | None, list[dict], float | None]:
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
        unpriced_exit = any(p["realized_pnl"] is None for p in closed.values())
        realized = session_pnl(trades, today)
        if strat.key == "qqq_credit_spread":
            spread = await db.scalar(select(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == strat.key, QqqSpreadSession.session_date == today))
            # The runner books the two legs after the entry order settles.
            if spread and spread.status == "entering" and not open_legs:
                return None, list(closed.values()), None if unpriced_exit else realized
            if spread and (spread.realized_pnl is not None or spread.status in ("closed", "error")):
                realized = spread.realized_pnl
            if spread:
                _spread_closes(closed, trades, spread)
        elif strat.key == "spy_iron_fly":
            flies = (await db.scalars(select(XspFlySession).where(
                XspFlySession.strategy_key == strat.key,
                or_(XspFlySession.session_date == today,
                    XspFlySession.status.in_(("entering", "open", "error")))))).all()
            for fly in flies:
                if fly.session_date == today:
                    realized = _fly_realized(fly)
                _apply_fly_fills(open_legs, fly)
                _fly_closes(closed, fly, today)

    return list(open_legs.values()), list(closed.values()), None if unpriced_exit else realized


async def live_positions(strat, today: date) -> dict:
    positions, closed, realized = await _holdings(strat, today)
    closed.sort(key=lambda leg: (_timestamp(leg["exit_time"]).timestamp()
                                 if leg["exit_time"] else float("-inf")), reverse=True)
    if positions is None:
        return {"positions": None, "closed_positions": closed, "realized_pnl": realized,
                "unrealized_pnl": None}
    marks = await _marks(p["symbol"] for p in positions)
    for position in positions:
        mark = marks.get(position["symbol"])
        entry = position["entry_price"]
        action = "SELL" if position["side"] == "short" else "BUY"
        position.update(mark=mark, unrealized_pnl=(
            round(leg_gross_pnl(action, entry, mark, position["quantity"]), 2)
            if mark is not None and entry is not None else None))
    pnls = [p["unrealized_pnl"] for p in positions]
    return {"positions": positions, "closed_positions": closed, "realized_pnl": realized,
            "unrealized_pnl": None if None in pnls else round(sum(pnls), 2)}
