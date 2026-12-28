"""Trades closed at a price the app doesn't know (after a Kill, until its fills are read).

A position (a spread, a fly, a pin day's shares) counts as a whole: if one leg's price is
unknown the others say nothing about the result, so every total leaves the position out and
says so with a count (``unpriced_count``: positions, not legs). Never a silent 0, never
half a spread. Read-only."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import TradeRecord
from app.services.strategy_summary import et_date


def is_unpriced(t: TradeRecord) -> bool:
    """A closed record without its result. A leg closed in part earlier has a P&L already,
    so for an order that reached Alpaca the missing exit price is what tells."""
    return t.status == "closed" and (t.pnl is None or (bool(t.transmitted)
                                                       and t.exit_price is None))


def position_of(t: TradeRecord) -> tuple:
    """What the record belongs to. The strategies here trade at most one position a day, so
    its legs share the strategy and the entry day (New York); so do the shares a pin day
    delivers, booked as entered at that day's close. A record with no strategy of the app
    or no entry time stands alone."""
    from app.strategies.registry import get_strategy
    day = et_date(t.entry_time)
    if day is None or get_strategy(t.strategy_key or "") is None:
        return ("record", t.id)
    return (t.strategy_key, day)


def unknown_positions(trades) -> set[tuple]:
    """Pass every record, whatever its day: a position's legs can close on two days."""
    return {position_of(t) for t in trades if is_unpriced(t)}


async def unpriced_days(key: str) -> set[date]:
    """The trading days of one strategy whose result isn't known."""
    async with session_scope() as db:
        rows = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == key, TradeRecord.status == "closed"))).scalars().all()
    return ({et_date(t.entry_time) or et_date(t.exit_time) for t in rows if is_unpriced(t)}
            | set(await unbooked_closes(key)) | await unsettled_days(key)) - {None}


async def unsettled_days(key: str, today: date | None = None) -> set[date]:
    """QQQ days that are over without a result, until they are booked: a pin, one leg left over, an
    error with contracts still on record. An ordinary held day has its provisional figure and isn't
    here. Never $0, however long it takes."""
    from app.qqq_keys import QQQ_RECORD_KEYS
    if key not in QQQ_RECORD_KEYS:
        return set()
    from app.strategies.qqq_credit_spread import store
    return await store.days_without_figure(key, today)


async def unbooked_closes(key: str) -> dict[date, dict]:
    """The days closed at Alpaca that aren't booked yet (the QQQ spreads' ``hand_closes``). Their
    records are still open, so ``is_unpriced`` can't see them."""
    from app.strategies.qqq_credit_spread import hand_closes
    if key not in hand_closes.BOOKS_CLOSES_FOR:
        return {}
    return await hand_closes.unbooked(key)
