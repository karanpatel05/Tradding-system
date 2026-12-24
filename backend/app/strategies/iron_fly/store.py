"""Persistence for each iron fly: the per-day session row, per-leg TradeRecords, and the
strategy halt flag. The runner holds the session as a plain dict and saves
the whole thing after every state change."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.base import session_scope
from app.db.models import SystemFlag, TradeRecord, IronFlySession

HALT_FLAG = "xsp_fly_halt"
_HALT_FLAGS = {"xsp_iron_fly": HALT_FLAG}
# Every iron fly strategy key. XSP (cash-settled) only: the archived SPY fly was removed
# (ADR-0013); its session rows and its "spy_fly_halt" flag stay in the DB for the record,
# and the ledger reads its frozen expiry proofs through broker/legacy_spy.py.
FLY_KEYS = tuple(_HALT_FLAGS)
# "waiting": the 09:45 entry is waiting for clean data or a clean book (no order sent);
# a restart resumes it (user 2026-12-15).
_UNFINISHED = ("waiting", "entering", "open", "error")

_FIELDS = ("status", "reason", "mode", "ticker", "expiry", "close_time", "spot_at_entry",
           "body_strike", "contracts", "mid_credit", "net_credit", "max_loss", "legs",
           "fills", "extra_pnl", "fees", "realized_pnl", "settlement_price",
           "daily_loss_breached", "reconciliation", "entry_time", "closed_time")


def _db(v):
    """Datetimes are written as UTC: SQLite drops tzinfo, so an ET wall time stored as-is
    would read back as that wall time in UTC (16:00 ET -> 11:00 ET)."""
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(timezone.utc)
    return v


def _aware(dt):
    """SQLite drops tzinfo on read; stored values are UTC."""
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _to_dict(row: IronFlySession) -> dict:
    d = {"id": row.id, "strategy_key": row.strategy_key, "session_date": row.session_date}
    for f in _FIELDS:
        v = getattr(row, f)
        if isinstance(v, (list, dict)):
            v = deepcopy(v)
        d[f] = _aware(v)
    d["legs"] = d["legs"] or []
    d["fills"] = d["fills"] or []
    return d


async def get_session(key: str, d: date) -> dict | None:
    async with session_scope() as s:
        row = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key,
            IronFlySession.session_date == d))).scalars().first()
        return _to_dict(row) if row else None


async def create_session(key: str, d: date, **fields) -> dict | None:
    """Insert the day's row. None if one already exists (the idempotency guard).
    Every row is stamped reconciliation["account"] = the Alpaca account mode it was
    created under ("paper" | "live", app.broker.account_mode.mode(); BACKEND/QQQ share
    the key). ``mode`` stays the executor kind ("alpaca_paper"); rows from before this
    stamp mean "paper"."""
    from app.broker import account_mode
    rec = dict(fields.get("reconciliation") or {})
    rec.setdefault("account", account_mode.mode())
    fields = {**fields, "reconciliation": rec}
    try:
        async with session_scope() as s:
            row = IronFlySession(strategy_key=key, session_date=d,
                                **{k: _db(v) for k, v in fields.items() if k in _FIELDS})
            s.add(row)
            await s.flush()
            return _to_dict(row)
    except IntegrityError:
        return None


def _write_session(row: IronFlySession, sess: dict) -> None:
    for f in _FIELDS:
        if f in sess:
            v = sess[f]
            setattr(row, f, deepcopy(v) if isinstance(v, (list, dict)) else _db(v))


async def save(sess: dict) -> None:
    async with session_scope() as s:
        _write_session(await s.get(IronFlySession, sess["id"]), sess)


async def unfinished_before(key: str, d: date) -> list[dict]:
    """Earlier sessions with unfinished entry, open exposure or unresolved settlement."""
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key, IronFlySession.session_date < d,
            IronFlySession.status.in_(_UNFINISHED)))).scalars().all()
        return [_to_dict(r) for r in rows]


async def claim_waiting(sess_id: int) -> bool:
    """Atomically move a "waiting" row to "entering" (compare-and-swap): False when
    another writer (a pause, the kill switch, another runner) changed it first."""
    from sqlalchemy import update
    async with session_scope() as s:
        res = await s.execute(update(IronFlySession).where(
            IronFlySession.id == sess_id, IronFlySession.status == "waiting"
        ).values(status="entering"))
        return (res.rowcount or 0) == 1


async def close_waiting(key: str, reason: str) -> list:
    """Close the strategy's "waiting" rows (an entry wait that sent nothing) as skipped:
    a user Pause/Stop or the kill switch ends the wait for good, so re-activating later
    can never resume it and enter late. Returns the closed session dates."""
    from datetime import datetime, timezone
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key,
            IronFlySession.status == "waiting"))).scalars().all()
        for r in rows:
            r.status, r.reason = "skipped", reason
            r.closed_time = datetime.now(timezone.utc)
        return [r.session_date for r in rows]


async def has_unfinished(key: str) -> bool:
    """Open exposure or an entry in flight. A "waiting" day has sent nothing, so it
    doesn't hold a stop/exit open (a pause or restart closes it as skipped)."""
    async with session_scope() as s:
        return (await s.scalar(select(IronFlySession.id).where(
            IronFlySession.strategy_key == key,
            IronFlySession.status.in_(tuple(x for x in _UNFINISHED if x != "waiting"))
        ).limit(1))) is not None


def expected_broker(sess: dict, closed_trade_ids: set | frozenset = frozenset()) -> dict[str, int]:
    """Net qty per OCC symbol the session's own ORDER fills imply. Settlement and
    no-bid abandon bookings are not orders, so the broker still holds those legs.
    Legs closed by the kill switch (status "abandoned", or their TradeRecord closed
    outside the runner) are left out: the flatten's close isn't in the session."""
    skip = {l["symbol"] for l in sess.get("legs") or []
            if l.get("status") == "abandoned" or l.get("trade_id") in closed_trade_ids}
    to_occ = {l["symbol"]: (l.get("occ") or l["symbol"]).replace(" ", "")
              for l in sess.get("legs") or [] if l["symbol"] not in skip}
    out = {sym: 0 for sym in to_occ.values()}
    for f in sess.get("fills") or []:
        if f.get("kind") in ("settle", "abandon") or f["symbol"] in skip:
            continue
        sym = to_occ.get(f["symbol"], f["symbol"])
        out[sym] = out.get(sym, 0) + (1 if f["side"] == "BUY" else -1) * int(f["qty"])
    return out


async def broker_expected_positions(key: str) -> dict[str, int]:
    """What the app should hold at Alpaca for the fly right now: the order-fill net of every
    alpaca_paper session not yet settled (entering/open/error). Used by engine startup
    recovery instead of the fly's TradeRecords, which don't exist mid-entry and don't track
    a partial stop.

    Known gap (accepted): skipped/failed sessions are not read, so an XSP long wing
    abandoned at 0 during an entry unwind (still held at Alpaca until it expires) is not
    counted. A same-day restart after such an unwind reports "broker 1 vs local 0" for that
    wing; it clears at expiry. Restarts are not done 09:30-16:00 ET, so this is rare."""
    out: dict[str, int] = {}
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key, IronFlySession.mode == "alpaca_paper",
            IronFlySession.status.in_(("entering", "open", "error"))))).scalars().all()
        sessions = [_to_dict(r) for r in rows]
    ids = [l["trade_id"] for sess in sessions for l in sess.get("legs") or []
           if l.get("trade_id")]
    states = await trade_states(ids)
    closed = {i for i, st in states.items() if st.get("status") == "closed"}
    for sess in sessions:
        for sym, q in expected_broker(sess, closed).items():
            out[sym] = out.get(sym, 0) + q
    return {k: v for k, v in out.items() if v}


async def realized_total(key: str) -> float:
    """Sum of realized P&L ($, net of fees) over this strategy's finished Alpaca paper
    sessions. Sessions from the deleted simulator don't count toward equity."""
    from sqlalchemy import func
    async with session_scope() as s:
        v = (await s.execute(select(func.sum(IronFlySession.realized_pnl)).where(
            IronFlySession.strategy_key == key, IronFlySession.mode == "alpaca_paper",
            IronFlySession.realized_pnl.is_not(None)))).scalar()
        return float(v or 0.0)


async def recent_sessions(key: str, limit: int = 10) -> list[dict]:
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key).order_by(
            IronFlySession.session_date.desc()).limit(limit))).scalars().all()
        return [_to_dict(r) for r in rows]


# --- legs as TradeRecords ---------------------------------------------------------
async def finalize_entry(sess: dict, key: str, now: datetime) -> None:
    """Atomically: one open TradeRecord per filled leg + the session row as open."""
    async with session_scope() as s:
        real = sess.get("mode") == "alpaca_paper"
        for leg in sess["legs"]:
            if not leg.get("qty"):
                continue
            # Real Alpaca fills: the OCC symbol (matches the ledger, like QQQ's legs) and
            # transmitted=True so startup reconciliation compares them with Alpaca.
            sym = (leg.get("occ") or leg["symbol"]).replace(" ", "") if real \
                else leg["symbol"][:16]
            tr = TradeRecord(strategy_key=key, symbol=sym,
                             side="sell" if leg["action"] == "SELL" else "buy",
                             quantity=float(leg["qty"]), entry_price=leg["entry_price"],
                             stop=leg.get("stop_level"), entry_time=_db(now), status="open",
                             transmitted=real)
            s.add(tr)
            await s.flush()
            leg["trade_id"] = tr.id
        _write_session(await s.get(IronFlySession, sess["id"]), sess)


async def close_leg_trade(trade_id: int | None, exit_price: float, pnl: float,
                          now: datetime, *, session: dict | None = None) -> None:
    if trade_id is None:
        return
    async with session_scope() as s:
        if session is not None:
            # The session's close fill and the TradeRecord must commit together.
            # Otherwise restart can mistake our own close for an external kill.
            _write_session(await s.get(IronFlySession, session["id"]), session)
        tr = await s.get(TradeRecord, trade_id)
        if tr is None or tr.status != "open":
            return
        tr.status = "closed"
        tr.exit_price = exit_price
        tr.exit_time = _db(now)
        tr.pnl = round(pnl, 2)
        cost = (tr.entry_price or 0) * (tr.quantity or 0) * 100
        tr.return_pct = round(pnl / cost, 6) if cost else None


async def adjust_closed_legs(session: dict, updates: list[tuple]) -> list:
    """Save the session and re-price its CLOSED leg TradeRecords (trade_id, exit_price,
    pnl) in one transaction: the settlement true-up to Alpaca's official cash. Returns
    the trade ids it could not re-price (missing or not closed)."""
    skipped = []
    async with session_scope() as s:
        _write_session(await s.get(IronFlySession, session["id"]), session)
        for trade_id, exit_price, pnl in updates:
            if trade_id is None:
                continue
            tr = await s.get(TradeRecord, trade_id)
            if tr is None or tr.status != "closed":
                skipped.append(trade_id)
                continue
            tr.exit_price = exit_price
            tr.pnl = round(pnl, 2)
            cost = (tr.entry_price or 0) * (tr.quantity or 0) * 100
            tr.return_pct = round(pnl / cost, 6) if cost else None
    return skipped


async def settled_since(key: str, since: date) -> list[dict]:
    """The strategy's settled sessions on or after ``since``, oldest first."""
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key, IronFlySession.status == "settled",
            IronFlySession.session_date >= since).order_by(
            IronFlySession.session_date))).scalars().all()
        return [_to_dict(r) for r in rows]


async def trade_states(trade_ids: list[int]) -> dict[int, dict]:
    if not trade_ids:
        return {}
    async with session_scope() as s:
        rows = (await s.execute(select(TradeRecord).where(
            TradeRecord.id.in_(trade_ids)))).scalars().all()
        return {r.id: {"status": r.status, "pnl": r.pnl, "exit_price": r.exit_price}
                for r in rows}


# --- persisted halt ---------------------------------------------------------------
async def halt_reason(*, key: str) -> str | None:
    async with session_scope() as s:
        row = await s.get(SystemFlag, _HALT_FLAGS[key])
        return (row.reason or "halted") if row and row.on else None


async def set_halt(reason: str, *, key: str) -> None:
    async with session_scope() as s:
        flag = _HALT_FLAGS[key]
        row = await s.get(SystemFlag, flag)
        if row is None:
            s.add(SystemFlag(key=flag, on=True, reason=reason))
        else:
            row.on, row.reason = True, reason


async def clear_halt(*, key: str) -> bool:
    async with session_scope() as s:
        row = await s.get(SystemFlag, _HALT_FLAGS[key])
        was = bool(row and row.on)
        if row is not None:
            row.on, row.reason = False, ""
        return was
