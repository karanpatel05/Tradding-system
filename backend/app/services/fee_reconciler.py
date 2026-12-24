"""Next-day true-up of each strategy's fee estimate with Alpaca's actual fees (ADR-0012).

Same day, every strategy books its own estimate in its own session store (XSP: $0.61 per
contract per fill; QQQ: $0.04), and its intraday checks keep using it. Alpaca posts the
real FEE activities later, under the trade date: per-execution rows about 15 minutes
after a fill, the daily ORF/TAF/REG/CAT totals overnight (CAT after midnight UTC).

This reconciler reads them (GET only) and fills ``strategy_fee_actuals``, one row per
(strategy, trading day). It never rewrites a session row, and only looks at terminal
days (before today, New York): it can't change an intraday daily-loss evaluation or race
a runner's save. The P&L views add ``estimated - actual`` for a booked day.

Idempotent: each pass recomputes a day's split from the FEE rows Alpaca returns, merged
by fee activity id with those already stored, and ``actual`` is the sum of the stored
shares (never added to). A late row updates ``actual`` and keeps the status.
Estimates measured from the 2026-12-07 paper actuals: alpaca-fees-2026-12-08.md in the
team's shared notes.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.broker.activities import account_activities, public
from app.db.base import session_scope
from app.db.models import StrategyFeeActual
from app.services import fee_actuals as fa
from app.services.strategy_summary import today_et

logger = logging.getLogger("trading.services.fee_reconciler")
ET = ZoneInfo("America/New_York")

INTERVAL = 30 * 60            # seconds between passes
LOOKBACK_DAYS = 7             # terminal days re-read each pass while not final
POST_WINDOW_DAYS = 2          # a day's FEE rows post by D + 2 (keyed on their own date)
CUTOFF_DAYS = 3               # after D + 3 a day still missing types books as "cutoff"
BOOKED = ("complete", "cutoff")
_logged: set[tuple] = set()


def _log_once(level: int, key: tuple, msg: str, *args) -> None:
    if key in _logged:
        logger.debug(msg, *args)
        return
    _logged.add(key)
    logger.log(level, msg, *args)


def expected_types(bases: dict[str, dict[str, Decimal]]) -> set[str]:
    """The fee types Alpaca should post for a day with these fills."""
    contracts = sum(b["contracts"] for b in bases.values())
    sold = sum(b["sold"] for b in bases.values())
    index = sum(b["index_contracts"] for b in bases.values())
    out: set[str] = set()
    if contracts > 0:
        out |= {"OCC", "ORF", "CAT"}
    if sold > 0:
        out |= {"TAF", "REG"}
    if index > 0:
        out |= {"ICF", "EPI"}
    return out


async def estimated_fees(key: str, day: date) -> float:
    """What the strategy booked as fees for ``day`` in its own store (its estimate)."""
    from app.strategies.registry import get_strategy
    strat = get_strategy(key)
    if strat is None:
        return 0.0
    v = await strat.booked_fees(day)
    return round(float(v or 0.0), 2)


def _status(existing: str | None, complete: bool, day: date, today: date) -> str:
    if existing in BOOKED:
        return existing                          # a late row keeps the status
    if complete:
        return "complete"
    return "cutoff" if today > day + timedelta(days=CUTOFF_DAYS) else "pending"


async def reconcile_day(day: date, owners: fa.FillOwners, *,
                        now: datetime | None = None) -> dict[str, dict]:
    """Book ``day`` (a terminal trading day) for every strategy with app fills on it.
    Returns {strategy: {estimated, actual, status}}. Raises on unreadable activities."""
    today = today_et(now)
    if day >= today:
        raise ValueError(f"{day} is not a terminal day (today is {today})")
    fills = await account_activities(("FILL",), on=day)
    if not fills:
        return {}
    rows = await account_activities(("FEE",), after=day - timedelta(days=1),
                                    until=day + timedelta(days=POST_WINDOW_DAYS + 1))
    fees = [public(r) for r in rows
            if r.get("activity_type") == "FEE" and str(r.get("date") or "") == day.isoformat()]
    bases = fa.fill_bases(fills, day, owners)
    alloc = {str(f["id"]): fa.allocate(f, bases) for f in fees}
    kind = {str(f["id"]): str(f.get("activity_sub_type") or "").upper() for f in fees}
    present = set(kind.values())
    complete = expected_types(bases) <= present

    stray = sum((split.get(fa.UNATTRIBUTED, Decimal(0)) for split in alloc.values()), Decimal(0))
    if stray > 0:
        _log_once(logging.WARNING, ("unattributed", day, str(stray)),
                  "Fees %s: $%s of Alpaca's fees belong to fills that are not the app's "
                  "(shared account); left unattributed", day, stray)

    out: dict[str, dict] = {}
    changed: dict[str, dict] = {}            # only these are logged as booked
    async with session_scope() as s:
        stored = set((await s.execute(select(StrategyFeeActual.strategy_key).where(
            StrategyFeeActual.day == day))).scalars().all())
    # Strategies booked before but with no attributed fills now are revisited too, so
    # their shares of re-read fee rows are dropped.
    keys = sorted({k for k in bases if k != fa.UNATTRIBUTED} | stored)
    stamp = datetime.now(timezone.utc)
    for key in keys:
        estimated = await estimated_fees(key, day)
        shares = {fid: {"type": kind[fid], "amount": float(split[key])}
                  for fid, split in alloc.items() if key in split}
        async with session_scope() as s:
            row = (await s.execute(select(StrategyFeeActual).where(
                StrategyFeeActual.strategy_key == key,
                StrategyFeeActual.day == day))).scalars().first()
            if row is None:
                row = StrategyFeeActual(strategy_key=key, day=day, fee_ids={})
                s.add(row)
            # Rows re-read this pass are re-split from scratch (a share that vanished is
            # dropped); rows not returned this time keep their stored share.
            merged = {fid: v for fid, v in (row.fee_ids or {}).items() if fid not in alloc}
            merged.update(shares)
            status = _status(row.status if row.id else None, complete, day, today)
            before = ((row.status, row.actual, row.estimated, row.fee_ids or {})
                      if row.id else None)
            row.fee_ids = merged
            row.actual = round(float(sum(Decimal(str(v["amount"])) for v in merged.values())), 2)
            row.estimated = estimated
            if status in BOOKED and row.booked_at is None:
                row.booked_at = stamp
            row.status = status
            out[key] = {"estimated": row.estimated, "actual": row.actual, "status": status}
            if before != (row.status, row.actual, row.estimated, merged):
                changed[key] = out[key]
    # Days stay open to late fee rows for a few days, so most passes re-read an unchanged
    # day: log only what changed (a new row, a status, an amount or a fee row).
    if changed:
        logger.info("Fees %s booked: %s", day, changed)
    return out


async def _final(day: date, today: date) -> bool:
    """Booked for every strategy and past the window for late rows: no more reads."""
    if today <= day + timedelta(days=CUTOFF_DAYS + 1):
        return False
    async with session_scope() as s:
        rows = (await s.execute(select(StrategyFeeActual).where(
            StrategyFeeActual.day == day))).scalars().all()
    return bool(rows) and all(r.status in BOOKED for r in rows)


async def reconcile_pending(now: datetime | None = None) -> dict[str, dict]:
    """One pass over the last LOOKBACK_DAYS terminal days that aren't final."""
    today = today_et(now)
    days = [today - timedelta(days=i) for i in range(1, LOOKBACK_DAYS + 1)]
    days = [d for d in days if d.weekday() < 5 and not await _final(d, today)]
    if not days:
        return {}
    owners = await fa.load_fill_owners()
    out = {}
    for d in sorted(days):
        booked = await reconcile_day(d, owners, now=now)
        if booked:
            out[d.isoformat()] = booked
    return out


# No passes while the market is open (plus settlement/expiry booking afterwards): the
# reconciler only books terminal days, and its reads would spend the shared Alpaca
# request budget the entries' 1 s re-pricing needs.
QUIET_START = dtime(9, 30)
QUIET_END = dtime(16, 15)


def in_market_hours(now: datetime | None = None) -> bool:
    et = (now or datetime.now(timezone.utc)).astimezone(ET)
    return et.weekday() < 5 and QUIET_START <= et.time() < QUIET_END


async def monitor_fees(interval: float = INTERVAL) -> None:
    """Startup pass, then one every ``interval``, outside market hours. Read-only."""
    while True:
        if not in_market_hours():
            try:
                await reconcile_pending()
            except Exception:  # noqa: BLE001 - retried next pass
                logger.exception("Fee reconciliation pass failed")
        await asyncio.sleep(interval)


# --- the P&L views ------------------------------------------------------------------
async def trueups(key: str | None = None) -> dict[tuple[str, str], dict]:
    """{(strategy, ISO day): {estimated, actual, status}} for booked days."""
    q = select(StrategyFeeActual).where(StrategyFeeActual.status.in_(BOOKED))
    if key is not None:
        q = q.where(StrategyFeeActual.strategy_key == key)
    async with session_scope() as s:
        rows = (await s.execute(q)).scalars().all()
    return {(r.strategy_key, r.day.isoformat()): {"estimated": r.estimated, "actual": r.actual,
                                                  "status": r.status} for r in rows}


def apply_to_days(key: str, days: dict[str, dict], ups: dict[tuple[str, str], dict]) -> dict[str, dict]:
    """Day rows ({date, pnl, fees?, ...}) with a booked day's P&L moved from the estimate
    to Alpaca's actual fees (``pnl + estimated - actual``, never both). Each priced row
    gets ``fees`` (the amount: the actual once booked, else the row's estimate, None
    when unknown), ``fees_status`` ("estimated"|"actual") and ``gross`` = pnl + fees
    (services/fee_display)."""
    from app.services.fee_display import day_fees, gross
    out = {}
    for d, row in days.items():
        if row.get("pnl") is None:
            # Unpriced: the fees booked so far stay (today's partial figure uses them);
            # no gross beside a missing net.
            out[d] = {**row, "fees": row.get("fees"), "fees_status": "estimated",
                      "gross": None}
            continue
        up = ups.get((key, d))
        fees, status = day_fees(key, d, row.get("fees"), ups)
        if up is None:
            new = {**row}
        else:
            new = {**row, "pnl": round(row["pnl"] + up["estimated"] - up["actual"], 2),
                   "fees_estimated": up["estimated"], "fees_actual": up["actual"]}
        new.update(fees=fees, fees_status=status, gross=gross(new["pnl"], fees))
        out[d] = new
    return out


def day_adjustments(ups: dict[tuple[str, str], dict]) -> dict[str, float]:
    """{ISO day: sum over strategies of (estimated - actual)} for the journal."""
    out: dict[str, float] = {}
    for (_, d), up in ups.items():
        out[d] = round(out.get(d, 0.0) + up["estimated"] - up["actual"], 2)
    return out
