"""Persistence for each iron fly: the per-day session row, per-leg TradeRecords, and the
strategy halt flag. The runner holds the session as a plain dict and saves
the whole thing after every state change."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db.base import session_scope
from app.db.models import SystemFlag, TradeRecord, IronFlySession

HALT_FLAG = "spy_fly_halt"
_HALT_FLAGS = {"spy_iron_fly": HALT_FLAG, "xsp_iron_fly": "xsp_fly_halt"}
# Every iron fly strategy key (SPY: physically settled; XSP: cash-settled).
FLY_KEYS = tuple(_HALT_FLAGS)
_UNFINISHED = ("entering", "open", "error", "expiry_pending", "shares_open")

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
    """Insert the day's row. None if one already exists (the idempotency guard)."""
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


async def record_expiry(session: dict, before: str, option_closes: list[tuple],
                        stock_basis: float | None = None, entry_times: dict | None = None) -> dict:
    """Commit one evidence transition, retiring options and creating any delivered shares together."""
    async with session_scope() as db:
        changed = await db.execute(update(IronFlySession).where(
            IronFlySession.id == session["id"], IronFlySession.status == before
        ).values(status=session["status"]))
        row = await db.get(IronFlySession, session["id"])
        if not changed.rowcount:
            return _to_dict(row)   # Another worker finished reconciliation.
        for leg, price, pnl in option_closes:
            trade_id = leg.get("trade_id")
            if entry_times and not trade_id:
                trade = TradeRecord(strategy_key=session["strategy_key"],
                                    symbol=leg["occ"].replace(" ", ""),
                                    side="sell" if leg["action"] == "SELL" else "buy",
                                    quantity=leg["qty"], entry_price=leg["entry_price"],
                                    entry_time=_db(entry_times[leg["role"]]), status="open",
                                    transmitted=True)
                db.add(trade)
                await db.flush()
                leg["trade_id"] = trade.id
            else:
                trade = await db.get(TradeRecord, trade_id)
            if trade is None or trade.status != "open":
                raise ValueError(f"Option trade {trade_id} changed during expiry reconciliation")
            trade.status, trade.exit_price, trade.pnl = "closed", price, pnl
            trade.exit_time = _db(session["close_time"])
            cost = (trade.entry_price or 0) * trade.quantity * 100
            trade.return_pct = round(pnl / cost, 6) if pnl is not None and cost else None
        if session["status"] == "shares_open":
            evidence = session["reconciliation"]["expiry"]
            shares = evidence["shares"]
            stock = TradeRecord(strategy_key=session["strategy_key"], symbol="SPY",
                                side="buy" if shares > 0 else "sell", quantity=abs(shares),
                                entry_price=stock_basis, entry_time=_db(session["close_time"]),
                                status="open", transmitted=True)
            db.add(stock)
            await db.flush()
            evidence["stock_trade_id"] = stock.id
        _write_session(row, session)
        return _to_dict(row)


async def delivered_share_exit(key: str, trade_id: int | None) -> dict | None:
    if trade_id is None:
        return None
    async with session_scope() as db:
        stock = await db.get(TradeRecord, trade_id)
        if (stock is None or stock.strategy_key != key or stock.symbol != "SPY"
                or not stock.transmitted or stock.status != "closed" or not stock.broker_order_id
                or stock.exit_time is None or stock.exit_price is None or stock.exit_price <= 0):
            return None
        return {"order_id": stock.broker_order_id, "price": stock.exit_price,
                "time": _aware(stock.exit_time), "quantity": stock.quantity, "side": stock.side}


async def has_recorded_legs(key: str, symbols: list[str]) -> bool:
    async with session_scope() as db:
        return (await db.scalar(select(TradeRecord.id).where(
            TradeRecord.strategy_key == key, TradeRecord.symbol.in_(symbols)).limit(1))) is not None


async def unfinished_before(key: str, d: date) -> list[dict]:
    """Earlier sessions with unfinished entry, open exposure or unresolved settlement."""
    async with session_scope() as s:
        rows = (await s.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == key, IronFlySession.session_date < d,
            IronFlySession.status.in_(_UNFINISHED)))).scalars().all()
        return [_to_dict(r) for r in rows]


async def has_unfinished(key: str) -> bool:
    async with session_scope() as s:
        return (await s.scalar(select(IronFlySession.id).where(
            IronFlySession.strategy_key == key, IronFlySession.status.in_(_UNFINISHED)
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
            IronFlySession.status.in_(("entering", "open", "error", "expiry_pending"))))).scalars().all()
        sessions = [_to_dict(r) for r in rows]
    ids = [l["trade_id"] for sess in sessions for l in sess.get("legs") or []
           if l.get("trade_id")]
    states = await trade_states(ids)
    closed = {i for i, st in states.items() if st.get("status") == "closed"}
    for sess in sessions:
        for sym, q in expected_broker(sess, closed).items():
            out[sym] = out.get(sym, 0) + q
    return {k: v for k, v in out.items() if v}


async def spy_settlement_versions() -> list:
    """A revision for each SPY expiry row used by recovery's multi-source comparison.

    Option retirement, delivered-lot creation and every confirmed stock reduction
    update the corresponding session and TradeRecord in the same transaction.
    """
    async with session_scope() as db:
        return (await db.execute(select(IronFlySession.id, IronFlySession.status,
                                        IronFlySession.updated_at).where(
            IronFlySession.strategy_key == "spy_iron_fly", IronFlySession.mode == "alpaca_paper",
            IronFlySession.status.in_(("expiry_pending", "shares_open", "settled"))
        ).order_by(IronFlySession.id))).all()


async def spy_expiry_adjustments(days: set[date]) -> tuple[dict[str, int], int]:
    """Signed option contracts retired by official activities and SPY shares delivered.

    Include settled days forever: the entry-side tagged fills also remain in Alpaca's
    order history after broker processing, even when a delivered share lot was sold.
    """
    retired: dict[str, int] = {}
    shares = 0
    async with session_scope() as db:
        rows = (await db.execute(select(IronFlySession.legs, IronFlySession.reconciliation).where(
            IronFlySession.strategy_key == "spy_iron_fly", IronFlySession.mode == "alpaca_paper",
            IronFlySession.session_date.in_(days)))).all()
    for legs, reconciliation in rows:
        proof = (reconciliation or {}).get("expiry") or {}
        if proof.get("status") != "confirmed":
            continue
        shares += proof["shares"]
        for leg in legs:
            outcome = proof["legs"].get(leg["role"])
            if outcome:
                symbol = (leg.get("occ") or leg["symbol"]).replace(" ", "")
                qty = outcome["quantity"] * (1 if leg["action"] == "BUY" else -1)
                retired[symbol] = retired.get(symbol, 0) + qty
    return retired, shares


async def spy_expiry_pending() -> dict[str, int]:
    """Exact expired contracts whose broker lifecycle records are still publishing."""
    out = {}
    async with session_scope() as db:
        rows = (await db.execute(select(IronFlySession).where(
            IronFlySession.strategy_key == "spy_iron_fly", IronFlySession.mode == "alpaca_paper",
            IronFlySession.status == "expiry_pending",
            IronFlySession.close_time <= _db(datetime.now(timezone.utc))))).scalars().all()
        for row in rows:
            if ((row.reconciliation or {}).get("expiry") or {}).get("status") == "pending":
                for symbol, qty in expected_broker(_to_dict(row)).items():
                    if qty:
                        out[symbol] = qty
    return out


async def open_spy_deliveries() -> list[dict]:
    """Match each open share TradeRecord to its proved stock allocation and exit intents."""
    from app.broker.alpaca_client import tag
    from app.db.models import OrderIntent

    async with session_scope() as db:
        rows = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == "spy_iron_fly", TradeRecord.symbol == "SPY",
            TradeRecord.transmitted.is_(True), TradeRecord.status == "open"))).scalars().all()
        if not rows:
            return []
        reconciliations = await db.execute(select(IronFlySession.id, IronFlySession.reconciliation).where(
            IronFlySession.strategy_key == "spy_iron_fly", IronFlySession.mode == "alpaca_paper",
            IronFlySession.status == "shares_open"))
        delivered = {}
        for session_id, rec in reconciliations:
            proof = (rec or {}).get("expiry") or {}
            if proof.get("status") == "confirmed":
                delivered[proof.get("stock_trade_id")] = session_id, proof["shares"]
        lots = []
        for row in rows:
            session_id, signed = delivered.get(row.id, (None, 0))
            if (not row.entry_time or not signed or (signed > 0) != (row.side == "buy")
                    or not 0 <= row.quantity <= abs(signed)):
                raise ValueError("SPY stock lot differs from confirmed broker delivery")
            intents = await db.scalars(select(OrderIntent).where(
                OrderIntent.strategy_key == "spy_iron_fly", OrderIntent.symbol == "SPY",
                OrderIntent.intent == ("exit_long" if signed > 0 else "exit_short"),
                OrderIntent.created_at >= row.entry_time))
            refs = {tag(i.client_order_ref): (i.perm_id, i.quantity, i.status) for i in intents}
            lots.append({"id": row.id, "session_id": session_id, "start": _aware(row.entry_time), "qty": signed,
                         "remaining": int(row.quantity), "refs": refs})
        return lots


async def record_spy_stock_fills(lot: dict, remaining: int, fills: list[dict], *, working: bool) -> None:
    """Store all confirmed stock fills and the remaining quantity in one transaction.

    An older observation cannot undo a newer reduction, including when startup and the
    operator kill both observe the same fills. Closed rows retain the original quantity.
    """
    closed = sum(fill["quantity"] for fill in fills)
    price = sum(fill["quantity"] * fill["price"] for fill in fills) / closed
    terminal = remaining == 0 and not working
    values = {"quantity": abs(lot["qty"]) if terminal else abs(remaining)}
    if terminal:
        last = fills[-1]
        values.update(status="closed", exit_price=price, broker_order_id=last["order_id"],
                      exit_time=_db(datetime.fromisoformat(last["time"])))
    async with session_scope() as db:
        changed = await db.execute(update(TradeRecord).where(
            TradeRecord.id == lot["id"], TradeRecord.status == "open",
            TradeRecord.quantity == lot["remaining"]).values(**values))
        if not changed.rowcount:
            return
        trade = await db.get(TradeRecord, lot["id"])
        if trade.entry_price is not None:
            trade.pnl = round((price - trade.entry_price) * closed *
                              (1 if trade.side == "buy" else -1), 2)
            cost = trade.entry_price * closed
            trade.return_pct = round(trade.pnl / cost, 6) if cost else None
        session = await db.get(IronFlySession, lot["session_id"])
        rec = deepcopy(session.reconciliation)
        rec["expiry"]["stock_fills"] = fills
        session.reconciliation = rec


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
