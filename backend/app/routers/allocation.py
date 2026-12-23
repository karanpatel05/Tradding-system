"""Fund allocation: how the live account equity is split between strategies."""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.broker import account_mode
from app.services import fund_allocation as fa
from app.services import market
from app.services.journal import log_event
from app.services.strategy_summary import ET, today_et
from app.strategies.registry import get_strategy

router = APIRouter(prefix="/api/allocation", tags=["allocation"])


class AllocationBody(BaseModel):
    allocations: dict[str, float]


def next_snapshot_at(now: datetime | None = None) -> str | None:
    """ET ISO time of the next 09:30 snapshot on a trading day."""
    now = (now or datetime.now(ET)).astimezone(ET)
    day: date = now.date()
    for offset in range(11):
        d = day + timedelta(days=offset)
        at = datetime.combine(d, fa.SNAPSHOT_TIME, ET)
        if at <= now:
            continue
        if market.regular_session_close(d) is not None:
            return at.isoformat()
    return None


async def _body() -> dict:
    percents, saved = await fa.get_percents()
    equity = await fa._preview_equity()
    sizing = fa.compute(equity, percents) if equity is not None else {}
    strategies = []
    for key, percent in percents.items():
        now = sizing.get(key)
        cap = account_mode.strategy_cap(key)                  # the live cap; None when there is none
        position = now["position"] if now else None
        strategies.append({
            "key": key, "name": get_strategy(key).name, "percent": percent,
            "fund_now": now["fund"] if now else None,
            "position_now": position,
            "min_rule": now["min_rule"] if now else None,
            "cap": cap,
            "position_capped": (None if position is None
                                else position if cap is None else min(position, cap)),
            "unit": fa.UNIT_LABEL[key], "per_unit": fa.UNIT_CAPITAL[key],
        })
    return {
        "equity": equity, "equity_available": equity is not None,
        "as_of": datetime.now(ET).isoformat(), "saved": saved,
        "strategies": strategies, "total_percent": round(sum(percents.values()), 2),
        "today": await fa.today_snapshot(today_et()),  # read-only: a GET never creates the snapshot
        "next_snapshot_at": next_snapshot_at(),
    }


@router.get("")
async def get_allocation() -> dict:
    return await _body()


@router.put("")
async def put_allocation(body: AllocationBody) -> dict:
    try:
        saved = await fa.save_percents(body.allocations)
    except fa.AllocationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    parts = ", ".join(f"{get_strategy(k).name} {v:g}%" for k, v in saved.items())
    await log_event(f"Fund allocation updated: {parts}", category="action")
    return {**await _body(), "applies_from": "next snapshot"}
