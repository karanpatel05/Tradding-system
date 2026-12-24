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
                           OptionPositionRecord, TradeRecord)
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

async def _provisional(start: date, end: date) -> dict[date, float]:
    """{day: provisional realized P&L} of QQQ spreads held to expiry at max loss whose
    broker outcome isn't booked yet. Their leg records stay open (the ledger still
    holds them) so no closed trade carries it; once the expiry reconciler books the day
    the legs close on that same day with the actual P&L and this entry drops out."""
    try:
        from app.strategies.qqq_credit_spread.store import provisional_by_day
        return await provisional_by_day(start, end)
    except Exception:  # noqa: BLE001 - one strategy's store must not break the journal
        logger.exception("QQQ provisional P&L unavailable for the journal")
        return {}


UNATTRIBUTED = "unattributed"
PROVISIONAL_KEY = "qqq_credit_spread"    # the only strategy with provisional P&L today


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


def _by_strategy(closed_trades, closed_opts, fee_ups: dict[str, float] | None,
                 provisional: float | None) -> list[dict]:
    """The day's P&L per strategy, net of fees, from the same parts as the day's
    ``realized_pnl`` (each row rounded to the cent, so their sum can differ from it by a
    cent). ``fee_ups`` only when the day total applies them. Strategies with no P&L
    that day are left out; what can't be attributed is "unattributed"."""
    pnl: dict[str, float] = {}

    def add(k: str, v: float) -> None:
        pnl[k] = pnl.get(k, 0.0) + v
    for t in closed_trades:
        add(_strategy_of(t.strategy_key), t.pnl or 0.0)
    for o in closed_opts:
        add(_strategy_of(o.get("source")), o["pnl"] or 0.0)
    for k, v in (fee_ups or {}).items():
        add(k, v)
    if provisional is not None:
        add(PROVISIONAL_KEY, provisional)
    rows = []
    for k in sorted(pnl, key=lambda x: (x == UNATTRIBUTED, x)):
        prov = provisional is not None and k == PROVISIONAL_KEY
        row = {"key": k, "name": _strategy_name(k), "pnl": round(pnl[k], 2),
               "status": "provisional" if prov else "settled"}
        if prov:
            row["provisional_pnl"] = provisional
        rows.append(row)
    return rows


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

    days = []
    for d in sorted(set(closed_by_day) | set(open_by_day) | set(opt_closed_by_day)
                    | set(provisional)):
        day_trades = closed_by_day.get(d, [])
        day_opts = opt_closed_by_day.get(d, [])
        open_n = open_by_day.get(d, 0)
        pnl = sum(t.pnl or 0.0 for t in day_trades) + sum(o["pnl"] or 0.0 for o in day_opts)
        wins = sum(1 for t in day_trades if (t.pnl or 0.0) > 0) \
             + sum(1 for o in day_opts if (o["pnl"] or 0.0) > 0)
        closed_n = len(day_trades) + len(day_opts)
        adj = fee_adj.get(d.isoformat())
        if adj is not None and closed_n:
            pnl += adj
        pnl += provisional.get(d, 0.0)
        days.append({
            "date": d.isoformat(),
            "realized_pnl": round(pnl, 2),
            **({"pnl_status": "provisional", "provisional_pnl": provisional[d]}
               if d in provisional else {}),
            "fees": "actual" if adj is not None and closed_n else "estimated",
            "trade_count": closed_n + open_n,
            "closed_count": closed_n,
            "open_count": open_n,
            "win_count": wins,
            "win_rate": round(wins / closed_n, 4) if closed_n else 0.0,
            "by_strategy": _by_strategy(
                day_trades, day_opts,
                fee_split.get(d.isoformat()) if adj is not None and closed_n else None,
                provisional.get(d)),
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
    realized = sum(t.pnl or 0.0 for t in day_trades if t.status == "closed") \
             + sum(o["pnl"] or 0.0 for o in day_opts if o["status"] == "closed")
    from app.services.fee_reconciler import day_adjustments, trueups
    ups = await trueups()
    adj = day_adjustments(ups).get(day.isoformat())
    closed_any = any(t.status == "closed" for t in day_trades) or \
        any(o["status"] == "closed" for o in day_opts)
    if adj is not None and closed_any:
        realized += adj                          # ADR-0012: booked days' real fees
    provisional = (await _provisional(day, day)).get(day)
    if provisional is not None:
        realized += provisional

    return {
        "date": day.isoformat(),
        "realized_pnl": round(realized, 2),
        **({"pnl_status": "provisional", "provisional_pnl": provisional}
           if provisional is not None else {}),
        "fees": "actual" if adj is not None and closed_any else "estimated",
        "by_strategy": _by_strategy(
            [t for t in day_trades if t.status == "closed"],
            [o for o in day_opts if o["status"] == "closed"],
            _fee_ups_by_day(ups).get(day.isoformat()) if adj is not None and closed_any
            else None,
            provisional),
        "trades": [_trade_to_dict(t) for t in day_trades],
        "option_trades": [
            {"source": o["source"], "underlying": o["underlying"], "status": o["status"],
             "contracts": o["contracts"], "pnl": o["pnl"],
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
        "pnl": t.pnl,
        "return_pct": t.return_pct,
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
