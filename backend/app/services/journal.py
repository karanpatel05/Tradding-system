"""Logging + journal/calendar services.

``log_event`` is the single writer used everywhere (engine decisions, trades,
auth/system events). Calendar P&L is aggregated from closed ``TradeRecord`` rows
grouped by the date of their ``exit_time`` — computed in Python so it behaves
identically on SQLite and Postgres.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import (BuilderPositionRecord, JournalNote, LogEntry,
                           OptionPositionRecord, QqqSpreadSession, TradeRecord)
from app.services.strategy_summary import et_date   # market (New York) day

logger = logging.getLogger("trading.journal")

VALID_CATEGORIES = {"action", "signal", "trade", "decision", "system"}


async def log_event(
    message: str,
    *,
    category: str = "action",
    level: str = "info",
    strategy_key: str | None = None,
    symbol: str | None = None,
    data: dict | None = None,
) -> None:
    """Persist a structured log entry. Never raises into the caller — logging a
    decision must not break the decision."""
    if category not in VALID_CATEGORIES:
        category = "action"
    from app.broker import account_mode
    if account_mode.is_live() and not message.startswith("[LIVE]"):
        message = f"[LIVE] {message}"     # real money: every journal line says so
    try:
        async with session_scope() as session:
            session.add(LogEntry(
                level=level, category=category, strategy_key=strategy_key,
                symbol=symbol, message=message, data=data,
            ))
    except Exception:  # noqa: BLE001
        logger.exception("Failed to persist log event: %s", message)


async def get_logs(limit: int = 200, category: str | None = None,
                   strategy_key: str | None = None) -> list[dict]:
    async with session_scope() as session:
        stmt = select(LogEntry).order_by(LogEntry.ts.desc()).limit(limit)
        if category:
            stmt = stmt.where(LogEntry.category == category)
        if strategy_key:
            stmt = stmt.where(LogEntry.strategy_key == strategy_key)
        rows = (await session.execute(stmt)).scalars().all()
    return [_log_to_dict(r) for r in rows]




def _tc_dollars(rec) -> float:
    """TC option pnl is stored per-share; dollars = pnl x 100 x contracts."""
    return round((rec.pnl or 0.0) * 100 * (rec.contracts or 1), 2)


async def _option_rows(session) -> list[dict]:
    """TC + Builder option positions, normalized for calendar aggregation.
    Builder pnl is already dollars; TC converts per-share -> dollars."""
    tc = (await session.execute(select(OptionPositionRecord))).scalars().all()
    br = (await session.execute(select(BuilderPositionRecord))).scalars().all()
    rows: list[dict] = []
    for r in tc:
        rows.append({"source": "triple_calendar", "underlying": r.underlying,
                     "status": r.status, "entry_time": r.entry_time,
                     "exit_time": r.exit_time, "contracts": r.contracts or 1,
                     "pnl": _tc_dollars(r) if r.status == "closed" else None})
    for r in br:
        rows.append({"source": "builder", "underlying": r.underlying,
                     "status": r.status, "entry_time": r.entry_time,
                     "exit_time": r.exit_time, "contracts": r.contracts or 1,
                     "pnl": (round(r.pnl, 2) if r.pnl is not None else 0.0)
                            if r.status == "closed" else None})
    return rows

async def _provisional(start: date, end: date) -> dict[date, dict[str, float]]:
    """{day: {strategy: provisional realized P&L}} of QQQ spreads held to expiry at max loss whose
    broker outcome isn't booked yet. Their leg records stay open (the ledger still
    holds them) so no closed trade carries it; once the expiry reconciler books the day
    the legs close on that same day with the actual P&L and this entry drops out."""
    try:
        async with session_scope() as s:
            rows = (await s.execute(select(QqqSpreadSession).where(
                QqqSpreadSession.status == "expiry_pending",
                QqqSpreadSession.session_date >= start,
                QqqSpreadSession.session_date <= end))).scalars().all()
        out: dict[date, dict[str, float]] = {}
        for r in rows:                         # each day to the strategy its row names
            if (r.data or {}).get("provisional_pnl") and r.realized_pnl is not None:
                day, k = out.setdefault(r.session_date, {}), _strategy_of(r.strategy_key)
                day[k] = round(day.get(k, 0.0) + r.realized_pnl, 2)
        return out
    except Exception:  # noqa: BLE001 - one strategy's store must not break the journal
        logger.exception("QQQ provisional P&L unavailable for the journal")
        return {}


UNATTRIBUTED = "unattributed"


def _total(provisional: dict[str, float] | None) -> float | None:
    return None if provisional is None else round(sum(provisional.values()), 2)


def _gross(net, fees):
    from app.services.fee_display import gross
    return gross(net, fees)


def _strategy_of(key: str | None) -> str:
    from app.strategies.registry import get_strategy
    return key if key and get_strategy(key) is not None else UNATTRIBUTED


def _strategy_name(key: str) -> str:
    if key == UNATTRIBUTED:
        return "Other"
    from app.strategies.registry import get_strategy
    strat = get_strategy(key)
    return strat.name if strat is not None else key


def _fee_ups_by_day(ups: dict[tuple[str, str], dict]) -> dict[str, dict[str, float]]:
    """{ISO day: {strategy: estimated - actual}}: the per-strategy split of
    fee_reconciler.day_adjustments."""
    out: dict[str, dict[str, float]] = {}
    for (key, d), up in ups.items():
        k = _strategy_of(key)
        out.setdefault(d, {})
        out[d][k] = out[d].get(k, 0.0) + up["estimated"] - up["actual"]
    return out


def _known(closed_trades, unknown: set[tuple]) -> tuple[list, dict[str, int]]:
    """(the closed trades with a known result, {strategy: positions left out}): a position
    with an unpriced leg is left out whole (services/unpriced)."""
    from app.services.unpriced import position_of
    left: dict[str, set] = {}
    known = []
    for t in closed_trades:
        pos = position_of(t)
        if pos in unknown:
            left.setdefault(_strategy_of(t.strategy_key), set()).add(pos)
        else:
            known.append(t)
    return known, {k: len(v) for k, v in left.items()}


async def _unbooked() -> dict[date, dict[str, int]]:
    """{day: {strategy: 1}}: a result that isn't known although no closed record says so: closed at
    Alpaca and not booked yet, or gone into the expiry without a figure (services/unpriced)."""
    from app.qqq_keys import QQQ_RECORD_KEYS
    from app.services.unpriced import unbooked_closes, unsettled_days
    out: dict[date, dict[str, int]] = {}
    for key in QQQ_RECORD_KEYS:
        for d in set(await unbooked_closes(key)) | await unsettled_days(key):
            out.setdefault(d, {})[key] = 1
    return out


def _day_totals(closed_trades, closed_opts, unknown: set[tuple], adj: float | None,
                fee_ups: dict[str, float] | None, provisional: dict[str, float] | None,
                unbooked: dict[str, int] | None = None) -> dict:
    """One day's figures from its closed trades, for the calendar and the day detail.
    ``realized`` is None when every closed position has an unknown price; the fee true-up of
    a strategy with such a position is left out with it."""
    known, left = _known(closed_trades, unknown)
    left = {**(unbooked or {}), **left}
    applied = adj is not None and bool(known or closed_opts)
    if left:
        fee_ups = {k: v for k, v in (fee_ups or {}).items() if k not in left}
        adj = round(sum(fee_ups.values()), 2)
    pnl = sum(t.pnl or 0.0 for t in known) + sum(o["pnl"] or 0.0 for o in closed_opts)
    if applied:
        pnl += adj
    pnl += _total(provisional) or 0.0
    nothing = bool(left) and not known and not closed_opts and provisional is None
    wins = sum(1 for t in known if (t.pnl or 0.0) > 0) \
        + sum(1 for o in closed_opts if (o["pnl"] or 0.0) > 0)
    priced = len(known) + len(closed_opts)
    return {"realized": None if nothing else round(pnl, 2), "applied": applied, "wins": wins,
            "win_rate": round(wins / priced, 4) if priced else (None if left else 0.0),
            "unpriced": sum(left.values()),
            "by_strategy": _by_strategy(known, closed_opts, fee_ups if applied else None,
                                        provisional, left)}


def _by_strategy(closed_trades, closed_opts, fee_ups: dict[str, float] | None,
                 provisional: dict[str, float] | None, left: dict[str, int] | None = None) -> list[dict]:
    """The day's P&L per strategy, net of fees, from the same parts as the day's
    ``realized_pnl`` (each row rounded to the cent, so their sum can differ from it by a
    cent). ``fee_ups`` only when the day total applies them. Strategies with no P&L
    that day are left out; what can't be attributed is "unattributed". ``left``: positions
    with an unknown price per strategy, counted; ``pnl`` is None when there is nothing else."""
    pnl: dict[str, float | None] = {}
    left = left or {}

    def add(k: str, v: float) -> None:
        pnl[k] = pnl.get(k, 0.0) + v
    for t in closed_trades:
        add(_strategy_of(t.strategy_key), t.pnl or 0.0)
    for o in closed_opts:
        add(_strategy_of(o.get("source")), o["pnl"] or 0.0)
    for k, v in (fee_ups or {}).items():
        add(k, v)
    provisional = provisional or {}
    for k, v in provisional.items():
        add(k, v)
    for k in left:
        pnl.setdefault(k, None)
    rows = []
    for k in sorted(pnl, key=lambda x: (x == UNATTRIBUTED, x)):
        prov = k in provisional
        row = {"key": k, "name": _strategy_name(k), 
               "pnl": None if pnl[k] is None else round(pnl[k], 2),
               "status": "provisional" if prov else "settled",
               "unpriced_count": left.get(k, 0)}
        if prov:
            row["provisional_pnl"] = provisional[k]
        rows.append(row)
    return rows


async def _with_fees(rows: list[dict], day: date, ups: dict[tuple[str, str], dict],
                     applied: bool) -> dict:
    """Each by_strategy row gets ``fees`` (Alpaca's actual when this day's total applied
    the true-up, else the strategy's same-day estimate: the figure behind that row's
    pnl), ``fees_status`` and ``gross`` = pnl + fees. "Other" has no fee figure (None).
    Returns the day's {fees, fees_status}: None when any row's fees are unknown."""
    from app.services.fee_display import cents, gross
    from app.strategies.registry import get_strategy
    d = day.isoformat()
    for row in rows:
        fees, status = None, "estimated"
        # A strategy with an unpriced position has no fee figure for the rest alone.
        strat = (get_strategy(row["key"])
                 if row["key"] != UNATTRIBUTED and not row.get("unpriced_count") else None)
        if strat is not None:
            up = ups.get((row["key"], d))
            if applied and up is not None:
                fees, status = cents(up["actual"]), "actual"
            else:
                try:
                    from app.services.fee_display import fees_in_net
                    fees = await fees_in_net(strat, day)
                except Exception:  # noqa: BLE001 - fees are display only
                    logger.warning("Booked fees unavailable for %s %s", row["key"], d,
                                   exc_info=True)
                    fees = None
        row.update(fees=fees, fees_status=status, gross=gross(row["pnl"], fees))
    priced = [r for r in rows if r["pnl"] is not None]     # the fees of the known trades
    if (rows and not priced) or any(r["fees"] is None for r in priced):
        total = None
    else:
        total = round(sum(r["fees"] for r in priced), 2) if priced else 0.0
    status = ("actual" if priced and all(r["fees_status"] == "actual" for r in priced)
              else "estimated")
    return {"fees": total, "fees_status": status}


async def get_calendar(start: date, end: date) -> list[dict]:
    """Day-by-day summary between start and end (inclusive), by market (New York)
    date: stored times are UTC, and the UTC date rolls over at 19:00/20:00 ET.

    Closed trades are bucketed by their ``exit_time`` (realized P&L + win stats);
    still-open trades are bucketed by their ``entry_time`` so a trade shows up on
    the calendar the day it is *taken*, before it closes. Realized P&L and win rate
    are computed from closed trades only."""
    async with session_scope() as session:
        trades = (await session.execute(select(TradeRecord))).scalars().all()
        options = await _option_rows(session)

    closed_by_day: dict[date, list[TradeRecord]] = defaultdict(list)
    open_by_day: dict[date, int] = defaultdict(int)
    # Options (TC rolls/exits + Builder paper closes) count like trades: closed by
    # exit day (realized dollars), open by entry day.
    opt_closed_by_day: dict[date, list[dict]] = defaultdict(list)
    for o in options:
        if o["status"] == "closed" and o["exit_time"]:
            d = et_date(o["exit_time"])
            if start <= d <= end:
                opt_closed_by_day[d].append(o)
        elif o["status"] == "open" and o["entry_time"]:
            d = et_date(o["entry_time"])
            if start <= d <= end:
                open_by_day[d] += 1
    for t in trades:
        if t.status == "closed" and t.exit_time:
            d = et_date(t.exit_time)
            if start <= d <= end:
                closed_by_day[d].append(t)
        elif t.status == "open" and t.entry_time:
            d = et_date(t.entry_time)
            if start <= d <= end:
                open_by_day[d] += 1

    from app.services.fee_reconciler import day_adjustments, trueups
    ups = await trueups()
    fee_adj = day_adjustments(ups)               # ADR-0012: booked days' real fees
    fee_split = _fee_ups_by_day(ups)
    provisional = await _provisional(start, end)
    from app.services.unpriced import unknown_positions
    unknown = unknown_positions(trades)
    unbooked = {d: v for d, v in (await _unbooked()).items() if start <= d <= end}

    days = []
    for d in sorted(set(closed_by_day) | set(open_by_day) | set(opt_closed_by_day)
                    | set(provisional) | set(unbooked)):
        day_trades = closed_by_day.get(d, [])
        day_opts = opt_closed_by_day.get(d, [])
        open_n = open_by_day.get(d, 0)
        closed_n = len(day_trades) + len(day_opts)
        fig = _day_totals(day_trades, day_opts, unknown, fee_adj.get(d.isoformat()),
                          fee_split.get(d.isoformat()), provisional.get(d), unbooked.get(d))
        by_strategy = fig["by_strategy"]
        fee_total = await _with_fees(by_strategy, d, ups, fig["applied"])
        days.append({
            "date": d.isoformat(),
            "realized_pnl": fig["realized"],
            "unpriced_count": fig["unpriced"],
            **({"pnl_status": "provisional", "provisional_pnl": _total(provisional[d])}
               if d in provisional else {}),
            **fee_total,
            "gross": _gross(fig["realized"], fee_total["fees"]),
            "trade_count": closed_n + open_n,
            "closed_count": closed_n,
            "open_count": open_n,
            "win_count": fig["wins"],
            "win_rate": fig["win_rate"],
            "by_strategy": by_strategy,
        })
    return days


async def get_day_detail(day: date) -> dict:
    """Every trade, log, and the note for a single calendar day.

    Includes closed trades (by ``exit_time``) and open trades taken that day (by
    ``entry_time``) so a live trade appears as soon as it's entered. Realized P&L
    sums closed trades only, plus a QQQ spread's provisional max loss while it awaits
    the broker's exercise/assignment (``pnl_status: "provisional"``)."""
    async with session_scope() as session:
        trades = (await session.execute(select(TradeRecord))).scalars().all()
        options = await _option_rows(session)
        logs = (await session.execute(
            select(LogEntry).order_by(LogEntry.ts.asc())
        )).scalars().all()
        note = await session.get(JournalNote, day)
        note_text = note.text if note else ""

    day_trades = [
        t for t in trades
        if (t.status == "closed" and t.exit_time and et_date(t.exit_time) == day)
        or (t.status == "open" and t.entry_time and et_date(t.entry_time) == day)
    ]
    day_trades.sort(key=lambda t: (t.entry_time or t.exit_time or datetime.min))
    day_opts = [
        o for o in options
        if (o["status"] == "closed" and o["exit_time"] and et_date(o["exit_time"]) == day)
        or (o["status"] == "open" and o["entry_time"] and et_date(o["entry_time"]) == day)
    ]
    day_opts.sort(key=lambda o: (o["entry_time"] or o["exit_time"] or datetime.min))
    day_logs = [r for r in logs if et_date(r.ts) == day]
    from app.services.fee_reconciler import day_adjustments, trueups
    ups = await trueups()
    adj = day_adjustments(ups).get(day.isoformat())
    provisional = (await _provisional(day, day)).get(day)
    from app.services.unpriced import unknown_positions
    fig = _day_totals([t for t in day_trades if t.status == "closed"],
                      [o for o in day_opts if o["status"] == "closed"],
                      unknown_positions(trades), adj,       # adj: ADR-0012, the real fees
                      _fee_ups_by_day(ups).get(day.isoformat()), provisional,
                      (await _unbooked()).get(day))
    by_strategy = fig["by_strategy"]
    fee_total = await _with_fees(by_strategy, day, ups, fig["applied"])

    return {
        "date": day.isoformat(),
        "realized_pnl": fig["realized"],
        "unpriced_count": fig["unpriced"],
        **({"pnl_status": "provisional", "provisional_pnl": _total(provisional)}
           if provisional is not None else {}),
        **fee_total,
        "gross": _gross(fig["realized"], fee_total["fees"]),
        "by_strategy": by_strategy,
        # Per-trade fees aren't stored (a strategy books its fees per day); the day's
        # and each strategy's fees are above.
        "trades": [{**_trade_to_dict(t), "fees": None} for t in day_trades],
        "option_trades": [
            {"source": o["source"], "underlying": o["underlying"], "status": o["status"],
             "contracts": o["contracts"], "pnl": o["pnl"], "fees": None,
             "entry_time": o["entry_time"].isoformat() if o["entry_time"] else None,
             "exit_time": o["exit_time"].isoformat() if o["exit_time"] else None}
            for o in day_opts
        ],
        "logs": [_log_to_dict(r) for r in day_logs],
        "note": note_text,
    }


async def set_day_note(day: date, text: str) -> None:
    async with session_scope() as session:
        note = await session.get(JournalNote, day)
        if note:
            note.text = text
        else:
            session.add(JournalNote(day=day, text=text))


def _trade_to_dict(t: TradeRecord) -> dict:
    from app.services.unpriced import is_unpriced
    unpriced = is_unpriced(t)              # e.g. the kill closed it: no exit price yet
    return {
        "id": t.id,
        "strategy_key": t.strategy_key,
        "symbol": t.symbol,
        "side": t.side,
        "quantity": t.quantity,
        "entry_price": t.entry_price,
        "exit_price": t.exit_price,
        "entry_time": t.entry_time.isoformat() if t.entry_time else None,
        "exit_time": t.exit_time.isoformat() if t.exit_time else None,
        "pnl": None if unpriced else t.pnl,
        "return_pct": None if unpriced else t.return_pct,
        **({"price_unknown": True} if unpriced else {}),
        "status": t.status,
    }


def _log_to_dict(r: LogEntry) -> dict:
    return {
        "id": r.id,
        "ts": r.ts.isoformat() if r.ts else None,
        "level": r.level,
        "category": r.category,
        "strategy_key": r.strategy_key,
        "symbol": r.symbol,
        "message": r.message,
        "data": r.data,
    }
