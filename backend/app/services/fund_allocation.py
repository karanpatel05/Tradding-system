"""Fund allocation: split the live account equity between the listed strategies by
percentage, and turn each share into a position size."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import FundAllocation
from app.services.strategy_positions import tracked
from app.strategies.registry import list_strategies

# Capital one unit needs, per strategy (literal; not the per-unit env settings).
UNIT_CAPITAL: dict[str, float] = {"spy_iron_fly": 5000.0, "qqq_credit_spread": 1000.0}
UNIT_LABEL: dict[str, str] = {"spy_iron_fly": "fly", "qqq_credit_spread": "spread"}


class AllocationError(ValueError):
    pass


def listed_keys() -> list[str]:
    return [s.key for s in tracked(list_strategies())]


def position_for(fund: float, unit_capital: float) -> int:
    return int(math.floor(round(fund, 2) / unit_capital + 1e-9))


def compute(equity: float, percents: dict[str, float]) -> dict[str, dict]:
    out = {}
    for key, percent in percents.items():
        fund = round(equity * percent / 100, 2)
        out[key] = {"percent": percent, "fund": fund,
                    "position": position_for(fund, UNIT_CAPITAL[key]),
                    "unit": UNIT_LABEL[key], "per_unit": UNIT_CAPITAL[key]}
    return out


async def get_percents() -> tuple[dict[str, float], bool]:
    keys = listed_keys()
    async with session_scope() as db:
        rows = {r.strategy_key: r.percent
                for r in (await db.execute(select(FundAllocation))).scalars()}
    if not any(k in rows for k in keys):
        return {k: round(100.0 / len(keys), 2) for k in keys}, False
    return {k: round(float(rows.get(k, 0.0)), 2) for k in keys}, True


async def save_percents(percents: dict[str, float]) -> dict[str, float]:
    keys = listed_keys()
    missing = [k for k in keys if k not in percents]
    if missing:
        raise AllocationError(f"Missing percentage for: {', '.join(missing)}")
    unknown = [k for k in percents if k not in keys]
    if unknown:
        raise AllocationError(f"Unknown strategy: {', '.join(map(str, unknown))}")
    clean: dict[str, float] = {}
    for key in keys:
        value = percents[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise AllocationError(f"{key}: percentage must be a number")
        if not 0 <= value <= 100:
            raise AllocationError(f"{key}: percentage must be between 0 and 100")
        clean[key] = round(float(value), 2)
    total = round(sum(clean.values()), 2)
    if round(abs(total - 100.0), 2) > 0.01:
        raise AllocationError(f"Percentages must total 100.00 (currently {total:.2f})")
    now = datetime.now(timezone.utc)
    async with session_scope() as db:
        for key, value in clean.items():
            row = await db.get(FundAllocation, key)
            if row is None:
                db.add(FundAllocation(strategy_key=key, percent=value, updated_at=now))
            else:
                row.percent, row.updated_at = value, now
    return clean
