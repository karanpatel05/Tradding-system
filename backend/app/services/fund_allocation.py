"""Fund allocation: split the live account equity between the listed strategies by
percentage, and turn each share into a position size."""
from __future__ import annotations

import asyncio
import logging
import math
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.base import session_scope
from app.db.models import FundAllocation, FundSnapshot
from app.qqq_keys import QQQ_KEYS
from app.services.strategy_positions import tracked
from app.strategies.registry import list_strategies

logger = logging.getLogger("trading.fund_allocation")

SNAPSHOT_TIME = time(9, 30)
RETRY_SECONDS = 60
MAX_SLEEP_SECONDS = 3600

# Capital one unit needs, per strategy (literal; not the per-unit env settings).
# XSP: $3,000 per fly (the user, 2026-12-22; was $5,000).
UNIT_CAPITAL: dict[str, float] = {"xsp_iron_fly": 3000.0, **{k: 1000.0 for k in QQQ_KEYS}}
UNIT_LABEL: dict[str, str] = {"xsp_iron_fly": "fly", **{k: "spread" for k in QQQ_KEYS}}


class AllocationError(ValueError):
    pass


def listed_keys() -> list[str]:
    """Strategies that take a share of the fund: tracked, with a unit size, and not
    archived (an archived strategy never opens a new position)."""
    return [s.key for s in tracked(list_strategies())
            if s.key in UNIT_CAPITAL and not getattr(s, "archived", False)]


def min_rule_applies(fund: float, unit_capital: float) -> bool:
    """The user's minimum rule (2026-12-22): a positive fund below one unit still
    trades 1 unit, instead of 0."""
    return 0 < round(fund, 2) < unit_capital


def position_for(fund: float, unit_capital: float) -> int:
    """floor(fund / unit); 1 when a positive fund is below one unit (the minimum
    rule, never more than 1); 0 when the fund is 0 or less. The live cap applies
    afterwards (fund_sizing / the runners)."""
    if min_rule_applies(fund, unit_capital):
        return 1
    return max(0, int(math.floor(round(fund, 2) / unit_capital + 1e-9)))


def compute(equity: float, percents: dict[str, float]) -> dict[str, dict]:
    out = {}
    for key, percent in percents.items():
        fund = round(equity * percent / 100, 2)
        out[key] = {"percent": percent, "fund": fund,
                    "position": position_for(fund, UNIT_CAPITAL[key]),
                    "min_rule": min_rule_applies(fund, UNIT_CAPITAL[key]),
                    "unit": UNIT_LABEL[key], "per_unit": UNIT_CAPITAL[key]}
    return out


async def _journal_min_rule(allocations: dict[str, dict]) -> None:
    """One journal line per strategy the minimum rule sized, when the snapshot is made."""
    from app.services.journal import log_event
    for key, entry in allocations.items():
        if entry.get("min_rule"):
            await log_event(f"Fund ${entry['fund']:,.2f} below the ${entry['per_unit']:,.0f} unit: "
                            f"sizing 1 {entry['unit']} by the minimum rule",
                            category="decision", strategy_key=key)


def default_percents(keys: list[str]) -> dict[str, float]:
    """An even split over ``keys`` that totals exactly 100.00: each gets 100/n rounded
    down to the cent and the last listed key takes the remainder (three strategies:
    33.33 / 33.33 / 33.34)."""
    if not keys:
        return {}
    share = math.floor(10000 / len(keys)) / 100
    out = {k: share for k in keys}
    out[keys[-1]] = round(100.0 - share * (len(keys) - 1), 2)
    return out


_known: dict[str, float] | None = None       # the shares as last read or saved, see known_percent


def known_percent(key: str) -> float | None:
    """A strategy's share as this process last read or saved it, for a check that can't wait
    for the database. None: not read yet."""
    return None if _known is None else _known.get(key, 0.0)


def _note(percents: dict[str, float]) -> dict[str, float]:
    global _known
    _known = dict(percents)
    return percents


async def get_percents() -> tuple[dict[str, float], bool]:
    """(percent per listed strategy, saved?). Nothing saved for any listed key: the even
    default split, with 0% for a strategy that is off by default. Otherwise the saved values; a listed key with no saved row (a newly
    listed strategy) gets 0%, so a saved table that totalled 100% still does."""
    keys = listed_keys()
    async with session_scope() as db:
        rows = {r.strategy_key: r.percent
                for r in (await db.execute(select(FundAllocation))).scalars()}
    if not any(k in rows for k in keys):
        from app.broker.account_mode import off_by_default
        split = default_percents([k for k in keys if not off_by_default(k)])
        return _note({k: split.get(k, 0.0) for k in keys}), False
    return _note(_within_100({k: round(float(rows.get(k, 0.0)), 2) for k in keys})), True


def _within_100(percents: dict[str, float]) -> dict[str, float]:
    """An older version doesn't know a strategy that is off by default, so shares saved there can
    add up to more than 100 with its own: then it gets only what the others leave."""
    from app.broker.account_mode import off_by_default
    over = round(sum(percents.values()) - 100.0, 2)
    out = dict(percents)
    for k in [k for k in reversed(out) if off_by_default(k)]:
        if over <= 0.01:
            break
        cut = min(out[k], over)
        logger.warning("The saved shares add up to more than 100%%: %s counts with %.2f instead of %.2f",
                       k, out[k] - cut, out[k])
        out[k], over = round(out[k] - cut, 2), round(over - cut, 2)
    return out


async def save_percents(percents: dict[str, float]) -> dict[str, float]:
    from app.broker.account_mode import off_by_default
    keys = listed_keys()
    # A strategy that is off by default keeps its share when it isn't named: a page opened
    # before it was listed can still save the others.
    if (unnamed := [k for k in keys if k not in percents and off_by_default(k)]):
        now, _ = await get_percents()
        percents = {**percents, **{k: now[k] for k in unnamed}}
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
    return _note(clean)


@dataclass(frozen=True)
class FundSizing:
    snapshot_date: date
    equity: float
    percent: float
    fund: float
    position: int
    unit: str
    per_unit: float


async def read_equity() -> float | None:
    """Alpaca net liquidation, or None when it is missing, not a positive number, or the read fails."""
    try:
        from app.broker import account
        value = (await account.balances()).get("net_liquidation")
    except Exception:
        logger.warning("fund allocation: equity read failed", exc_info=True)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def _row_dict(row: FundSnapshot) -> dict:
    taken_at = row.taken_at
    if taken_at is not None and taken_at.tzinfo is None:    # SQLite returns naive UTC
        taken_at = taken_at.replace(tzinfo=timezone.utc)
    return {"session_date": row.session_date, "equity": row.equity, "taken_at": taken_at,
            "allocations": row.allocations, "source": row.source}


async def _existing(day: date) -> FundSnapshot | None:
    async with session_scope() as db:
        return (await db.execute(
            select(FundSnapshot).where(FundSnapshot.session_date == day))).scalar_one_or_none()


async def today_snapshot(day: date) -> dict | None:
    """The day's snapshot if one exists. Never creates one."""
    row = await _existing(day)
    return _row_dict(row) if row else None


async def snapshot_for(day: date, *, source: str = "on_demand") -> dict | None:
    """Get or create the day's snapshot. None when the market is closed that day or equity is unavailable."""
    row = await _existing(day)
    if row:
        return _row_dict(row)
    from app.services import market
    if market.regular_session_close(day) is None:
        return None
    equity = await read_equity()
    if equity is None:
        return None
    percents, _saved = await get_percents()
    allocations = compute(equity, percents)
    created = False
    try:
        async with session_scope() as db:
            db.add(FundSnapshot(session_date=day, equity=equity, allocations=allocations,
                                taken_at=datetime.now(timezone.utc), source=source))
        created = True
    except IntegrityError:
        pass  # another caller won the race; read its row below
    if created:
        try:
            await _journal_min_rule(allocations)
        except Exception:  # noqa: BLE001 - the snapshot stands without its journal line
            logger.warning("fund allocation: minimum-rule journal line failed", exc_info=True)
    row = await _existing(day)
    if row is None:
        logger.warning("fund allocation: snapshot for %s missing after an insert conflict", day)
        return None
    return _row_dict(row)


_monotonic = _time.monotonic      # test hook for the preview cache clock
EQUITY_PREVIEW_TTL = 30.0
_equity_cache: tuple[float, float | None] | None = None   # (monotonic stamp, equity)


def reset_equity_cache() -> None:
    global _equity_cache
    _equity_cache = None


async def _preview_equity() -> float | None:
    """read_equity() cached for EQUITY_PREVIEW_TTL seconds (previews only; sizing never uses it)."""
    global _equity_cache
    now = _monotonic()
    if _equity_cache is not None and now - _equity_cache[0] < EQUITY_PREVIEW_TTL:
        return _equity_cache[1]
    equity = await read_equity()
    from app.auth.session import monitor_request
    # Only a good read is cached, so a recovery shows at once; never for the read-only
    # monitor token (ADR-0023: its routes write no cache).
    if equity is not None and not monitor_request.get():
        _equity_cache = (_monotonic(), equity)
    return equity


def _cap(key: str) -> int | None:
    from app.broker.account_mode import strategy_cap
    return strategy_cap(key)


def _capped_units(key: str, units: int) -> int:
    from app.broker.account_mode import capped
    return capped(key, int(units))


async def _refresh_caps() -> None:
    """The dashboard's saved live caps (ADR-0025), read fresh before any sizing."""
    from app.services import strategy_caps
    await strategy_caps.refresh()


async def caps_for_display(keys) -> dict[str, int | None]:
    """The live cap per strategy as it stands, for the allocation view only (read-only:
    it never sizes or limits an order). The saved caps are read fresh first."""
    from app.broker.account_mode import strategy_cap
    from app.services import strategy_caps
    rows = await strategy_caps.refresh()      # read-only for the monitor: no mirror write
    return {key: strategy_cap(key, saved=rows) for key in keys}


async def fund_units(key: str, day: date) -> int | None:
    """What the allocation alone sizes today (uncapped): today's snapshot, else a
    projection from Alpaca equity. For the cap dialog and its audit row (context only)."""
    snap = await today_snapshot(day)
    if snap:
        entry = snap["allocations"].get(key)
    else:
        entry, equity = None, await _preview_equity()
        if equity is not None:
            percents, _saved = await get_percents()
            if key in percents:
                entry = compute(equity, percents)[key]
    return int(entry["position"]) if entry else None


async def preview_sizing(key: str, day: date) -> dict:
    """Read-only sizing preview for the Strategies screen. Never creates a snapshot.
    Today's snapshot wins once it exists (even if it lacks ``key``); otherwise a live
    preview from Alpaca equity (30 s cache) and the current percentages."""
    await _refresh_caps()
    snap = await today_snapshot(day)
    if snap:
        entry, equity, basis = snap["allocations"].get(key), snap["equity"], "today"
    else:
        entry, equity, basis = None, await _preview_equity(), None
        if equity is not None:
            basis = "projected"
            percents, _saved = await get_percents()
            if key in percents:
                entry = compute(equity, percents)[key]
    return {"basis": basis if equity is not None else None,
            "amount": entry["fund"] if entry else None,
            # min(fund sizing, the live cap): what the strategy would actually trade
            "units": _capped_units(key, entry["position"]) if entry else None,
            "max_units": _cap(key),
            "unit_label": UNIT_LABEL[key],
            "percent": entry["percent"] if entry else None,
            "equity": equity if entry else None,
            "snapshot_date": day.isoformat() if snap else None}


async def fund_sizing(key: str, day: date) -> FundSizing | None:
    snap = await snapshot_for(day)
    entry = snap["allocations"].get(key) if snap else None
    if entry is None:
        return None
    await _refresh_caps()                 # a cap saved from the dashboard counts at once
    from app.broker.account_mode import capped
    # The live mode cap (XSP_FLY_MAX_FLIES / QQQ_SPREAD_MAX_SPREADS, 1 by default in live):
    # a maximum, never a minimum; the runners cap their final quantity again.
    return FundSizing(snapshot_date=day, equity=snap["equity"], percent=entry["percent"],
                      fund=entry["fund"], position=capped(key, int(entry["position"])),
                      unit=entry["unit"], per_unit=entry["per_unit"])


async def run_snapshot_scheduler(now_fn=None, sleep=asyncio.sleep) -> None:
    """Take each trading day's snapshot at 09:30 ET, retrying every 60 s until the close. Never raises."""
    from app.services import market
    et = market.ET
    now_fn = now_fn or (lambda: datetime.now(et))
    done: date | None = None
    warned: date | None = None
    while True:
        wait = float(RETRY_SECONDS)
        try:
            now = now_fn()
            day = now.date()
            target = datetime.combine(day, SNAPSHOT_TIME, et)
            close = market.regular_session_close(day)
            if day == done or close is None or now >= close:
                wait = (datetime.combine(day + timedelta(days=1), SNAPSHOT_TIME, et) - now).total_seconds()
            elif now < target:
                wait = (target - now).total_seconds()
            elif await snapshot_for(day, source="scheduled"):
                done = day
                wait = 1.0
            elif warned != day:
                warned = day
                logger.warning("fund snapshot for %s unavailable; retrying every %ss", day, RETRY_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("fund snapshot scheduler error")
        await sleep(max(1.0, min(wait, MAX_SLEEP_SECONDS)))
