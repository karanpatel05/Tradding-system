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
from app.services.strategy_summary import ET, session_pnl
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


async def _holdings(strat, today: date) -> tuple[list[dict] | None, float | None]:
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
        unpriced_exit = any(t.status == "closed" and t.pnl is None for t in trades)
        realized = session_pnl(trades, today)
        if strat.key == "qqq_credit_spread":
            spread = await db.scalar(select(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == strat.key, QqqSpreadSession.session_date == today))
            # The runner books the two legs after the entry order settles.
            if spread and spread.status == "entering" and not open_legs:
                return None, None if unpriced_exit else realized
            if spread and (spread.realized_pnl is not None or spread.status in ("closed", "error")):
                realized = spread.realized_pnl
        elif strat.key == "spy_iron_fly":
            flies = (await db.scalars(select(XspFlySession).where(
                XspFlySession.strategy_key == strat.key,
                or_(XspFlySession.session_date == today,
                    XspFlySession.status.in_(("entering", "open", "error")))))).all()
            for fly in flies:
                if fly.session_date == today:
                    realized = _fly_realized(fly)
                _apply_fly_fills(open_legs, fly)

    return list(open_legs.values()), None if unpriced_exit else realized


async def live_positions(strat, today: date) -> dict:
    positions, realized = await _holdings(strat, today)
    if positions is None:
        return {"positions": None, "realized_pnl": realized, "unrealized_pnl": None}
    marks = await _marks(p["symbol"] for p in positions)
    for position in positions:
        mark = marks.get(position["symbol"])
        entry = position["entry_price"]
        action = "SELL" if position["side"] == "short" else "BUY"
        position.update(mark=mark, unrealized_pnl=(
            round(leg_gross_pnl(action, entry, mark, position["quantity"]), 2)
            if mark is not None and entry is not None else None))
    pnls = [p["unrealized_pnl"] for p in positions]
    return {"positions": positions, "realized_pnl": realized,
            "unrealized_pnl": None if None in pnls else round(sum(pnls), 2)}
