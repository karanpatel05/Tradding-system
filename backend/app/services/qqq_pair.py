"""The limit for all QQQ spreads together (ADR-0032 section 3), as the dashboard shows it. It
never reduces main. Saved like a cap, under ``QQQ_BOTH``; never saved, it follows main's cap.

Display only. What can't be read is None here, so nothing may size an order from it."""
from __future__ import annotations

import logging
from datetime import date

from sqlalchemy import select

from app import qqq_keys
from app.broker import account_mode
from app.qqq_keys import QQQ_BOTH

logger = logging.getLogger(__name__)

NOT_ENTERED = ("skipped", "missed", "unfilled", "failed")
OFF = (None, "idle", "stopped", "exiting")          # takes no new entry


def listed() -> bool:
    """There is more than main to limit."""
    return len(qqq_keys.QQQ_KEYS) > 1


def saved_limit(rows: dict[str, int] | None) -> int | None:
    """Paper ignores the table, as for every cap."""
    saved = (rows or {}).get(QQQ_BOTH) if account_mode.is_live() else None
    return saved if saved is None or most() is None else min(saved, most())


def most() -> int | None:
    """The highest limit that can mean anything: every spread at its own most."""
    return None if qqq_keys.QQQ_MOST is None else qqq_keys.QQQ_MOST * len(qqq_keys.QQQ_KEYS)


async def _today(key: str, day: date) -> tuple[str, dict] | None:
    from app.db.base import SessionLocal
    from app.db.models import QqqSpreadSession as S
    async with SessionLocal() as db:
        row = (await db.execute(select(S.status, S.data).where(
            S.strategy_key == key, S.session_date == day))).first()
    return (row[0], dict(row[1] or {})) if row else None


async def _switched_on(key: str) -> bool:
    from app.db.base import SessionLocal
    from app.db.models import StrategyState
    async with SessionLocal() as db:
        row = await db.get(StrategyState, key)
    return (row.status if row else None) not in OFF


async def _units(key: str, day: date, rows: dict[str, int], row) -> int | None:
    """What it sized today; before that, what it would size. None: can't be worked out."""
    status, data = row or ("pending", {})
    if status in NOT_ENTERED and not data.get("entry_quantity") and not data.get("lost"):
        # An order given up as lost still counts in full (``data.lost``), and one found filled
        # after all with what it filled (``data.late_filled``), as for the gate.
        return int(data.get("late_filled") or 0)
    if data.get("sized_qty") is not None:
        return int(data["sized_qty"])
    from app.services import fund_allocation
    units = await fund_allocation.fund_units(key, day)
    cap = account_mode.strategy_cap(key, saved=rows)
    return units if units is None or cap is None else min(units, cap)


def _largest_loss(row, units: int | None) -> float | None:
    """Dollars, before fees: a filled spread can lose its width less its credit, one that may
    still be sent its whole width."""
    from app.strategies.qqq_credit_spread.logic import WIDTH
    status, data = row or ("pending", {})
    signal = data.get("signal") or {}
    width = (abs(signal["short_strike"] - signal["long_strike"])
             if signal.get("short_strike") and signal.get("long_strike") else WIDTH)
    filled, credit = int(data.get("entry_quantity") or 0), data.get("filled_credit")
    if units is None or (filled and credit is None):
        return None
    entering = (status in ("pending", "entering") or data.get("entry_working")
                or data.get("unsettled") or data.get("lost"))
    left = max(0, units - filled)
    if not entering:                    # a late fill, but never one that is booked as held already
        left = min(left, int(data.get("late_filled") or 0))
    return round((filled * (width - float(credit or 0)) + left * width) * 100, 2)


async def pair(rows: dict[str, int] | None) -> dict | None:
    """``rows``: the saved caps as just read, None when they can't be. None while main is the
    only QQQ spread."""
    if not listed():
        return None
    out = {"key": QQQ_BOTH, "known": True, "limit": None, "follows_main": None,
           "used_by_main": None, "room": None, "max_loss_today": None}
    if rows is None and account_mode.is_live():
        return {**out, "known": False}
    from app.services.strategy_summary import today_et
    main, *others = qqq_keys.QQQ_KEYS
    rows, day = rows or {}, today_et()
    saved = saved_limit(rows)
    out.update(follows_main=saved is None,
               limit=account_mode.strategy_cap(main, saved=rows) if saved is None else saved)
    try:
        row = await _today(main, day)
        off = (row is None or row[0] == "pending") and not await _switched_on(main)
        used = 0 if off else await _units(main, day, rows, row)       # off, and nothing sent
        room = None if used is None or out["limit"] is None else max(0, out["limit"] - used)
        out.update(used_by_main=used, room=room)
        losses = [_largest_loss(row, used)]
        for key in others:
            row = await _today(key, day)
            if (row is None or row[0] == "pending") and not await _switched_on(key):
                continue                          # off, and nothing sent
            units = await _units(key, day, rows, row)
            if units is not None and room is not None and (row is None or row[0] == "pending"):
                units = min(units, room)
            losses.append(_largest_loss(row, units))
        out["max_loss_today"] = None if None in losses else round(sum(losses), 2)
    except Exception:  # noqa: BLE001 - display only: what isn't known stays null
        logger.warning("The numbers for both QQQ spreads can't be read", exc_info=True)
    return out
