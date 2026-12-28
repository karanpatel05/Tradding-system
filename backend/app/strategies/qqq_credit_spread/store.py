"""Persistence for the in-app QQQ spread: the per-day session row and the two leg
TradeRecords (transmitted=True: they are real Alpaca-paper fills, so startup
reconciliation compares them with the app-owned Alpaca ledger)."""
from __future__ import annotations

import copy
import logging
from datetime import date, datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.broker.ledger import LedgerIncomplete   # ledger imports this module only lazily (keep it so)
from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord

logger = logging.getLogger("trading.qqq_spread.store")

# Booked from broker expiration evidence (``expiry.reconcile_qqq_expiry``). Their
# ``data["expiry"]`` retires the legs in the app ledger, so no stale copy may undo them.
EXPIRY_BOOKED = ("settled", "shares_open")
# Rows that can still hold expired legs: the runner's after-close error or
# expiry_pending (knowingly held to expiry), or a day never resolved from a holding state.
EXPIRY_CANDIDATES = ("error", "expiry_pending", "entering", "open", "closing")


def _aware(dt):
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _to_dict(row: QqqSpreadSession) -> dict:
    return {"id": row.id, "strategy_key": row.strategy_key, "session_date": row.session_date,
            "status": row.status, "reason": row.reason or "",
            "data": copy.deepcopy(row.data or {}), "realized_pnl": row.realized_pnl,
            "updated_at": _aware(row.updated_at)}


async def get_session(key: str, d: date) -> dict | None:
    async with session_scope() as s:
        row = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.session_date == d))).scalars().first()
        return _to_dict(row) if row else None


async def create_session(key: str, d: date, status: str = "pending", reason: str = "",
                         data: dict | None = None) -> dict | None:
    """Insert the day's row; None if it already exists (the idempotency guard)."""
    try:
        async with session_scope() as s:
            row = QqqSpreadSession(strategy_key=key, session_date=d, status=status,
                                   reason=reason, data=copy.deepcopy(data or {}))
            s.add(row)
            await s.flush()
            return _to_dict(row)
    except IntegrityError:
        return None


def _misses_kill_booking(row: QqqSpreadSession, sess: dict) -> bool:
    """The stored day has the kill's real prices booked (``data.kill_close``, written by
    ``engine.kill_prices``) and this copy was read before that: writing it back would lose
    the day's P&L and fees for good, as nothing books a priced leg twice."""
    return bool((row.data or {}).get("kill_close")
                and not (sess.get("data") or {}).get("kill_close"))


async def save(sess: dict) -> None:
    async with session_scope() as s:
        row = await s.get(QqqSpreadSession, sess["id"])
        if _misses_kill_booking(row, sess):
            logger.warning("QQQ session %s: not overwriting the kill's booked prices from a "
                           "stale copy", row.session_date)
            return
        if (row.data or {}).get("trade_ids") and not (sess.get("data") or {}).get("trade_ids"):
            # Read before the leg records were opened: they would be opened a second time.
            logger.warning("QQQ session %s: not overwriting the day's leg records from a stale "
                           "copy", row.session_date)
            return
        if row.status in EXPIRY_BOOKED and sess.get("status") != row.status:
            # A runner copy read before the expiry booking would wipe the evidence the
            # ledger relies on and leave the closed leg records orphaned.
            logger.warning("QQQ session %s: not overwriting %s with %s from a stale copy",
                           row.session_date, row.status, sess.get("status"))
            return
        row.status = sess["status"]
        row.reason = sess.get("reason") or ""
        row.data = copy.deepcopy(sess.get("data") or {})
        row.realized_pnl = sess.get("realized_pnl")


async def recent_sessions(key: str, limit: int = 10) -> list[dict]:
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key).order_by(
            QqqSpreadSession.session_date.desc()).limit(limit))).scalars().all()
        return [_to_dict(r) for r in rows]


async def has_unfinished(key: str) -> bool:
    """A session still in flight on any day - entering (an entry order may be resting),
    open or closing: a Pause/Stop keeps the worker managing it (managed_exit). A
    "pending" day (nothing sent, incl. a saved entry wait) and finished or after-close
    days (error, expiry_pending: the expiry reconciler books them) are not."""
    async with session_scope() as s:
        return (await s.scalar(select(QqqSpreadSession.id).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.status.in_(("entering", "open", "closing"))).limit(1))) is not None


async def shares_open_sessions(key: str) -> list[dict]:
    """Days whose expiry delivered QQQ shares that are still open (ADR-0022 §9, §10)."""
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.status == "shares_open"))).scalars().all()
        return [_to_dict(r) for r in rows]


async def held_pin_sessions(key: str) -> list[dict]:
    """Days held to expiry as a pin (ADR-0022): shares may be delivered, the broker's
    booking is still to come (expiry_pending with an expected share delivery)."""
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.status == "expiry_pending"))).scalars().all()
        out = [_to_dict(r) for r in rows]
    return [x for x in out
            if int(((x["data"] or {}).get("held_to_expiry") or {}).get("expected_shares") or 0)]


async def unresolved_before(key: str, d: date) -> list[dict]:
    """Earlier days still marked as holding (or entering) a position."""
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key, QqqSpreadSession.session_date < d,
            QqqSpreadSession.status.in_(("entering", "open", "closing"))))).scalars().all()
        return [_to_dict(r) for r in rows]


async def open_leg_trades(key: str, short_occ: str, long_occ: str, qty: int,
                          short_px: float, long_px: float, now: datetime) -> dict[str, int]:
    """Two open TradeRecords (short leg sold, long leg bought). Returns their ids."""
    async with session_scope() as s:
        return await _open_legs_in(s, key, short_occ, long_occ, qty, short_px, long_px, now)


async def _open_legs_in(s, key: str, short_occ: str, long_occ: str, qty: int,
                        short_px: float, long_px: float, now: datetime) -> dict[str, int]:
    ids = {}
    for sym, side, px in ((short_occ, "sell", short_px), (long_occ, "buy", long_px)):
        tr = TradeRecord(strategy_key=key, symbol=sym, side=side, quantity=float(qty),
                         entry_price=round(px, 4), entry_time=now.astimezone(timezone.utc),
                         status="open", transmitted=True)
        s.add(tr)
        await s.flush()
        ids[side] = tr.id
    return ids


async def open_legs_and_save(sess: dict, short_occ: str, long_occ: str, qty: int,
                             short_px: float, long_px: float, now: datetime) -> bool:
    """The day's leg records and its row in ONE transaction: a crash can never leave records
    without their day, which the next start would open a second time. A day that already has
    its records gets no others: ``sess`` becomes the stored row, and False is returned."""
    async with session_scope() as s:
        row = await s.get(QqqSpreadSession, sess["id"])
        if (row.data or {}).get("trade_ids") or row.status in EXPIRY_BOOKED:
            logger.warning("QQQ session %s already has its leg records (%s); none opened",
                           row.session_date, row.status)
            stored = _to_dict(row)
            sess.clear()
            sess.update(stored)
            return False
        sess["data"]["trade_ids"] = await _open_legs_in(s, row.strategy_key, short_occ, long_occ,
                                                        qty, short_px, long_px, now)
        row.status = sess["status"]
        row.reason = sess.get("reason") or ""
        row.data = copy.deepcopy(sess["data"])
        row.realized_pnl = sess.get("realized_pnl")
    return True


async def add_to_open_legs(trade_ids: dict, extra: int, short_px: float, long_px: float) -> None:
    """A later fill of the day's entry (an order whose reply was lost, resolved after the
    day settled open): add ``extra`` contracts to each OPEN leg record at the blended
    entry price, so the records match what the account holds."""
    async with session_scope() as s:
        for side, tid in (trade_ids or {}).items():
            tr = await s.get(TradeRecord, tid)
            if tr is None or tr.status != "open" or extra <= 0:
                continue
            px = short_px if side == "sell" else long_px
            held = float(tr.quantity or 0)
            tr.entry_price = round(((tr.entry_price or 0) * held + px * extra) / (held + extra), 4)
            tr.quantity = held + extra


async def reprice_open_legs(trade_ids: dict, n: int, old: dict, new: dict) -> None:
    """``n`` of the day's spreads were booked open at ``old`` prices ({"sell": px,
    "buy": px}: the limit, or another order's average) and their own fill prices are now
    known (``new``): move each OPEN leg record's entry price to match."""
    async with session_scope() as s:
        for side, tid in (trade_ids or {}).items():
            tr = await s.get(TradeRecord, tid)
            if tr is None or tr.status != "open" or n <= 0 or side not in old or side not in new:
                continue
            q = float(tr.quantity or 0)
            if q <= 0:
                continue
            tr.entry_price = round((tr.entry_price or 0) + n * (new[side] - old[side]) / q, 4)


def blended_exit(side: str, entry: float, qty: float, pnl: float) -> float:
    """The single exit price that books ``pnl`` on ``qty`` contracts opened at ``entry``:
    the quantity-weighted average of every tranche's exit (broker and app fills)."""
    sign = 1 if side == "sell" else -1     # short leg profits when exit < entry
    return round((entry - sign * pnl / 100 / qty), 4)


def row_fee(fee_per_contract: float, held: int, shrunk: bool, original: int | None,
            final_fill: bool) -> float:
    """ADR-0012's estimate for one leg row, booked once at its final close: the
    contracts it opened plus those closed by fills, times the per-contract fee. A final
    close that is a settlement (worthless expiry, exercise) closes ``held`` contracts
    without a fill. The row's full size is what ``_finish_leg`` restores."""
    full = int(original) if (shrunk and original is not None and int(original) >= held > 0) \
        else held
    by_fills = full if final_fill else full - held
    return round(fee_per_contract * (full + by_fills), 2)


def _finish_leg(tr: TradeRecord, px: float, pnl: float, when: datetime,
                original: int | None, fee: float = 0.0) -> None:
    """Close a leg record whose last tranche exits at ``px`` with this call's ``pnl``.

    A row never partly closed keeps its quantity and ``px``. A row shrunk by earlier
    partial closes is restored to ``original`` - its OWN quantity before the first
    partial close, captured by ``close_leg_trades`` - with the exit blended across all
    its tranches, so quantity x (entry - exit) x 100 equals its booked P&L. A shrunk
    row whose original is unknown (booked before that capture existed) keeps the old
    shape - open remainder and last exit - and its return is unknown (None): its
    lifetime P&L has no cost basis to divide by.

    ``fee`` (ADR-0012, see ``row_fee``) comes off the row's P&L, like XSP's legs; the
    exit stays a PRICE, derived from the gross P&L, so quantity x (entry - exit) x 100
    is the gross and pnl = gross - fee."""
    held = int(tr.quantity or 0)
    shrunk = tr.pnl is not None            # only a partial close books P&L on an open row
    gross = round((tr.pnl or 0) + pnl, 2)
    total_pnl = round(gross - fee, 2)
    entry = tr.entry_price or 0
    tr.status = "closed"
    tr.exit_time = when
    tr.pnl = total_pnl
    if not shrunk:
        tr.exit_price = round(px, 4)
        cost = entry * held * 100
    elif original is not None and int(original) >= held > 0:
        full = int(original)
        tr.quantity = float(full)
        tr.exit_price = blended_exit(tr.side, entry, full, gross)
        cost = entry * full * 100
    else:
        tr.exit_price = round(px, 4)
        cost = 0
    tr.return_pct = round(total_pnl / cost, 6) if cost else None


def _original(originals: dict | None, tid) -> int | None:
    value = (originals or {}).get(str(tid))
    return int(value) if value is not None else None


async def _close_legs_in(s, trade_ids: dict, exit_prices: dict[str, float], now: datetime,
                         remaining: dict[str, int] | None, originals: dict | None,
                         fee_per_contract: float) -> float:
    """The leg rows' close inside the caller's transaction ``s`` (see close_leg_trades)."""
    booked = 0.0
    for side, tid in (trade_ids or {}).items():
        tr = await s.get(TradeRecord, tid)
        if tr is None or tr.status != "open":
            continue
        px = exit_prices.get(side)
        if px is None:
            continue
        left = int((remaining or {}).get(side, 0))
        closed_qty = int(tr.quantity or 0) - left
        if closed_qty <= 0:
            continue
        sign = 1 if side == "sell" else -1     # short leg profits when exit < entry
        pnl = round(sign * ((tr.entry_price or 0) - px) * closed_qty * 100, 2)
        booked += pnl
        if left > 0:
            if originals is not None and tr.pnl is None:
                originals.setdefault(str(tid), int(tr.quantity or 0))
            tr.quantity = float(left)
            tr.pnl = round((tr.pnl or 0) + pnl, 2)
            continue
        original = _original(originals, tid)
        fee = row_fee(fee_per_contract, int(tr.quantity or 0), tr.pnl is not None,
                      original, final_fill=True)
        booked -= fee
        _finish_leg(tr, px, pnl, now.astimezone(timezone.utc), original, fee)
    return round(booked, 2)


async def close_leg_trades(trade_ids: dict, exit_prices: dict[str, float], now: datetime,
                           remaining: dict[str, int] | None = None,
                           originals: dict | None = None,
                           fee_per_contract: float = 0.0) -> float:
    """Close (or shrink, when ``remaining`` leaves some open) the leg TradeRecords at
    these per-leg exit prices. Returns the $ P&L booked by this call.

    While some stay open the row holds the open quantity (what live-position views
    show). ``originals`` (the session's ``data["leg_quantity"]``, updated in place) maps
    each trade id to the row's own quantity before its first partial close; the final
    close restores that quantity with the blended exit (see ``_finish_leg``), net of the
    row's ADR-0012 fee estimate (``row_fee``), which the returned P&L includes."""
    async with session_scope() as s:
        return await _close_legs_in(s, trade_ids, exit_prices, now, remaining, originals,
                                    fee_per_contract)


async def close_legs_and_save(sess: dict, trade_ids: dict, exit_prices: dict[str, float],
                              now: datetime, apply, remaining: dict[str, int] | None = None,
                              originals: dict | None = None,
                              fee_per_contract: float = 0.0,
                              expected_open: int | None = None) -> float | None:
    """close_leg_trades and the session's save in ONE transaction (CODE REVIEWER on
    #188/#189): ``apply(booked)`` updates the session dict (its P&L, open_qty, the booked
    close ids) and that is written with the leg rows, so a cancel or crash can never leave
    the legs booked and the session not (the next pass would book $0). None (and nothing
    written) when the row is expiry-booked and the copy is stale, as save() refuses."""
    async with session_scope() as s:
        row = await s.get(QqqSpreadSession, sess["id"])
        if row.status in EXPIRY_BOOKED and sess.get("status") != row.status:
            logger.warning("QQQ session %s: not booking a close over %s from a stale copy",
                           row.session_date, row.status)
            return None
        if _misses_kill_booking(row, sess):
            logger.warning("QQQ session %s: not booking a close over the kill's booked prices "
                           "from a stale copy", row.session_date)
            return None
        stored_open = int(((row.data or {}).get("open_qty")) or 0)
        if expected_open is not None and stored_open != int(expected_open):
            # The copy's "before" is stale: another path booked this drop already (from its
            # own copy). Never a second booking, never the stored P&L overwritten - checked
            # by quantity, so a close booked in part can still book its later fill.
            logger.warning("QQQ session %s: open_qty is %s, not the copy's %s; not booking "
                           "again", row.session_date, stored_open, expected_open)
            return None
        booked = await _close_legs_in(s, trade_ids, exit_prices, now, remaining, originals,
                                      fee_per_contract)
        apply(booked)
        row.status = sess["status"]
        row.reason = sess.get("reason") or ""
        row.data = copy.deepcopy(sess.get("data") or {})
        row.realized_pnl = sess.get("realized_pnl")
    return booked


async def close_leg_trades_unpriced(trade_ids: dict, now: datetime) -> None:
    """The broker shows the legs flat but no fill price is known (closed outside the
    strategy): close the records so reconciliation agrees; P&L stays unknown."""
    async with session_scope() as s:
        for tid in (trade_ids or {}).values():
            tr = await s.get(TradeRecord, tid)
            if tr is not None and tr.status == "open":
                tr.status = "closed"
                tr.exit_time = now.astimezone(timezone.utc)


# --- provisional max loss while held to expiry ---------------------------------------
PROVISIONAL_REASON = "max loss, awaiting broker exercise/assignment"
PROVISIONAL_REASONS = {"itm": PROVISIONAL_REASON,
                       "otm": "expired worthless, awaiting the broker's expiry booking"}


async def provisional_max_loss(trade_ids: dict, originals: dict | None, width: float,
                               fee_per_contract: float) -> float | None:
    """The max loss of a spread held to expiry with both legs ITM (#131)."""
    return await provisional_expiry(trade_ids, originals, width, fee_per_contract, "itm")


async def provisional_expiry(trade_ids: dict, originals: dict | None, width: float,
                             fee_per_contract: float, kind: str) -> float | None:
    """ADR-0022: the provisional figure of a spread held through expiry. ``itm``: the
    max loss (below); ``otm``: both legs expire worthless (exits 0), the credit kept.
    The same settlement fee estimate either way, as the reconciler books an OPEXP."""
    if kind not in ("itm", "otm"):
        return None
    total = 0.0
    async with session_scope() as s:
        rows = {side: await s.get(TradeRecord, tid) for side, tid in (trade_ids or {}).items()}
        if set(rows) != {"sell", "buy"} or any(r is None or r.status != "open"
                                               for r in rows.values()):
            return None
        for side, tr in rows.items():
            held = int(tr.quantity or 0)
            if held <= 0:
                return None
            exit_px = width if (side == "sell" and kind == "itm") else 0.0
            sign = 1 if side == "sell" else -1
            total += round(sign * ((tr.entry_price or 0) - exit_px) * held * 100, 2)
            total -= row_fee(fee_per_contract, held, tr.pnl is not None,
                             _original(originals, tr.id), final_fill=False)
    return round(total, 2)


async def provisional_by_day(start: date, end: date) -> dict[date, float]:
    """{session_date: provisional realized P&L} for spreads held to expiry whose broker
    outcome is not booked yet (``expiry_pending`` with ``data.provisional_pnl``), for
    the journal. Once the reconciler books the day its legs carry the actual P&L."""
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.status == "expiry_pending",
            QqqSpreadSession.session_date >= start,
            QqqSpreadSession.session_date <= end))).scalars().all()
    out: dict[date, float] = {}
    for r in rows:
        if (r.data or {}).get("provisional_pnl") and r.realized_pnl is not None:
            out[r.session_date] = round(out.get(r.session_date, 0.0) + r.realized_pnl, 2)
    return out


# --- broker-confirmed expiration (see expiry.py) ----------------------------------
async def expiry_candidates(key: str, through: date) -> list[dict]:
    """Days up to ``through`` that may still hold expired legs."""
    async with session_scope() as s:
        rows = (await s.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == key, QqqSpreadSession.session_date <= through,
            QqqSpreadSession.status.in_(EXPIRY_CANDIDATES)))).scalars().all()
        return [_to_dict(r) for r in rows]


async def leg_records(trade_ids: dict) -> dict[str, dict]:
    """The leg TradeRecords by side ("sell"/"buy"), as plain dicts."""
    out = {}
    async with session_scope() as s:
        for side, tid in (trade_ids or {}).items():
            tr = await s.get(TradeRecord, tid) if tid is not None else None
            if tr is not None:
                out[side] = {"id": tr.id, "symbol": tr.symbol, "side": tr.side,
                             "quantity": tr.quantity, "entry_price": tr.entry_price,
                             "status": tr.status, "strategy_key": tr.strategy_key,
                             "pnl": tr.pnl, "exit_price": tr.exit_price}
    return out


async def record_expiry(sess: dict, before: str, closes: list[tuple],
                        exit_time: datetime, stock: dict | None = None) -> tuple[dict, bool]:
    """Commit one confirmed expiration in a single transaction: the session row (only
    if it still has status ``before``), the leg TradeRecords closed at their settlement
    prices, and any delivered-share TradeRecord. Returns (row, whether this call booked)."""
    async with session_scope() as db:
        changed = await db.execute(update(QqqSpreadSession).where(
            QqqSpreadSession.id == sess["id"], QqqSpreadSession.status == before
        ).values(status=sess["status"]))
        row = await db.get(QqqSpreadSession, sess["id"])
        if not changed.rowcount:
            return _to_dict(row), False        # another pass already booked it
        when = exit_time.astimezone(timezone.utc)
        for tid, price, pnl, *fee in closes:     # (id, price, gross pnl[, row fee])
            tr = await db.get(TradeRecord, tid)
            if tr is None or tr.status != "open":
                raise ValueError(f"QQQ leg trade {tid} changed during expiry reconciliation")
            _finish_leg(tr, price, pnl, when,
                        _original((row.data or {}).get("leg_quantity"), tid),
                        fee[0] if fee else 0.0)
        data = copy.deepcopy(sess.get("data") or {})
        if stock:
            lot = TradeRecord(strategy_key=row.strategy_key, symbol="QQQ", side=stock["side"],
                              quantity=float(stock["quantity"]), entry_price=stock["price"],
                              entry_time=when, status="open", transmitted=True)
            db.add(lot)
            await db.flush()
            data["expiry"]["stock_trade_id"] = lot.id
        row.reason = sess.get("reason") or ""
        row.data = data
        row.realized_pnl = sess.get("realized_pnl")
        return _to_dict(row), True


async def _hand_close_row(db, sess: dict) -> QqqSpreadSession | None:
    """The day's row, locked for this write, or None when it isn't the one ``sess`` was read as."""
    row = await db.get(QqqSpreadSession, sess["id"])
    changed = await db.execute(update(QqqSpreadSession).where(
        QqqSpreadSession.id == sess["id"], QqqSpreadSession.status == sess["status"],
    ).values(status=sess["status"]).execution_options(synchronize_session=False))
    await db.refresh(row)
    same = (row.data or {}).get("open_qty") == (sess.get("data") or {}).get("open_qty")
    return row if changed.rowcount and same else None


def _without_provisional(data: dict, realized: float | None, now: datetime) -> float | None:
    """Take back the figure of a held spread; returns the P&L booked before it."""
    figure = data.get("provisional_pnl")
    if not figure:
        return realized
    data["provisional_pnl"] = {**figure, "status": "superseded", "actual": None,
                               "booked_at": now.astimezone(timezone.utc).isoformat()}
    return figure.get("base")


async def book_hand_close(sess: dict, closes: dict, now: datetime) -> dict | None:
    """The whole spread was closed at Alpaca: both leg records, the order ids, the quantity, the
    status and the P&L in ONE transaction. None (nothing written) when the row changed since
    ``sess`` was read.

    The day ends ``settled`` and its contracts are named in ``data.expiry`` the way a confirmed
    expiry names them. So ``expiry_adjustments`` takes them out of the app's count, a stale copy
    can't overwrite the day (``save``), and an older version of the app does both as well."""
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    fee_each = QqqSpreadParams.fees_per_contract
    async with session_scope() as db:
        row = await _hand_close_row(db, sess)
        if row is None:
            return None
        data = copy.deepcopy(row.data or {})
        n, ids = int(closes["qty"]), data.get("trade_ids") or {}
        legs, total, fees = {}, 0.0, 0.0
        for role, side, action in (("short", "sell", "SELL"), ("long", "buy", "BUY")):
            tr = await db.get(TradeRecord, ids.get(side))
            if tr is None or tr.status != "open" or int(tr.quantity or 0) != n:
                return None
            sign, px = (1 if side == "sell" else -1), float(closes[role])
            original = _original(data.get("leg_quantity"), tr.id)
            fee = row_fee(fee_each, n, tr.pnl is not None, original, final_fill=True)
            cost = (closes.get("cost") or {}).get(role, px * n)      # exact, where the average is rounded
            gross = round(sign * ((tr.entry_price or 0) * n - cost) * 100, 2)
            _finish_leg(tr, px, gross, closes["at"].astimezone(timezone.utc), original, fee)
            total, fees = total + gross - fee, fees + fee
            legs[role] = {"symbol": tr.symbol, "quantity": n, "action": action, "events": [],
                          "settlement_price": px, "trade_id": tr.id}
        base = _without_provisional(data, row.realized_pnl, now)
        if base is None:                                # taken off the screens by ``mark_hand_close``
            base = data.get("hand_close_base")
        realized, debit = round((base or 0.0) + total, 2), round(closes["short"] - closes["long"], 4)
        at = now.astimezone(timezone.utc).isoformat()
        data["expiry"] = {"status": "confirmed", "issues": [], "source": "hand_close", "shares": 0,
                          "cash": 0.0, "legs": legs, "fees": round(fees, 2), "booked_at": at}
        data["hand_close"] = {"qty": n, "short_price": closes["short"], "long_price": closes["long"],
                              "debit": debit, "orders": closes["orders"], "booked_at": at}
        data["fees"] = round(float(data.get("fees") or 0.0) + round(fee_each * 2 * n, 2), 2)
        data["fees_status"], data["open_qty"], data["exit_debit"] = "estimated", 0, debit
        row.status, row.data, row.realized_pnl = "settled", data, realized
        row.reason = f"closed at Alpaca by hand @ {debit:.2f} debit; P&L ${realized:+,.2f}"
        await db.flush()
        return _to_dict(row)


async def hand_close_orders() -> dict[str, str]:
    """{leg id: strategy key} of the user's own orders that closed a booked day's spread."""
    async with session_scope() as db:
        rows = (await db.execute(select(QqqSpreadSession.strategy_key, QqqSpreadSession.data).where(
            QqqSpreadSession.status == "settled"))).all()
    return {str(o["leg_id"]): key for key, data in rows
            for o in ((data or {}).get("hand_close") or {}).get("orders") or []}


async def days_marked(key: str, reason: str) -> list[tuple[date, dict]]:
    """(day, data) of the error days whose reason starts like this."""
    async with session_scope() as db:
        return [(d, data or {}) for d, data in (await db.execute(select(
            QqqSpreadSession.session_date, QqqSpreadSession.data).where(
            QqqSpreadSession.strategy_key == key, QqqSpreadSession.status == "error",
            QqqSpreadSession.reason.startswith(reason)))).all()]


async def days_without_figure(key: str, today: date | None = None) -> set[date]:
    """Days that are over, held contracts and have no result: waiting for the broker's expiry booking
    without a provisional figure, or ended as an error, or never finished, with a leg record still
    open. However long the booking takes, such a day stays here. ``today``: the caller's day."""
    from app.services.strategy_summary import today_et
    async with session_scope() as db:
        rows = (await db.execute(select(
            QqqSpreadSession.session_date, QqqSpreadSession.status, QqqSpreadSession.data).where(
            QqqSpreadSession.strategy_key == key, QqqSpreadSession.status.in_(EXPIRY_CANDIDATES)))).all()
        still_open = set((await db.execute(select(TradeRecord.id).where(
            TradeRecord.strategy_key == key, TradeRecord.status == "open"))).scalars())
    today, out = today or today_et(), set()
    for day, status, data in rows:
        data = data or {}
        if status == "expiry_pending":
            unknown = not data.get("provisional_pnl")
        else:                       # today's open trade is simply still running
            unknown = (status == "error" or day < today) and bool(
                still_open & set((data.get("trade_ids") or {}).values()))
        if unknown:
            out.add(day)
    return out


async def mark_hand_close(sess: dict, reason: str, so_far: dict) -> bool:
    """Closed at Alpaca, but not explained: an error day without the result of a held spread. The
    leg records stay open for booking by hand. False when the row changed since it was read."""
    async with session_scope() as db:
        row = await _hand_close_row(db, sess)
        if row is None:
            return False
        data = copy.deepcopy(row.data or {})
        # What was booked before is no result of the day either, but it counts when the rest is booked.
        base = _without_provisional(data, row.realized_pnl, datetime.now(timezone.utc))
        if base is not None:
            data["hand_close_base"] = base
        row.realized_pnl = None
        data["hand_close_so_far"] = so_far
        row.status, row.reason, row.data = "error", reason, data
        return True


async def note_expiry_alert(session_id: int, issue: str) -> bool:
    """Record an expiry-reconciliation issue on the session row. True the first time
    this issue is seen for the session (alert now), False after (already alerted),
    across restarts. Only touches ``data["expiry_alerts"]``."""
    issue = issue[:500]
    async with session_scope() as db:
        row = await db.get(QqqSpreadSession, session_id)
        if row is None:
            return True
        data = copy.deepcopy(row.data or {})
        seen = data.setdefault("expiry_alerts", [])
        if issue in seen:
            return False
        seen.append(issue)
        row.data = data
        return True


async def expiry_versions(key: str) -> list:
    """A revision per expiry-booked row, for recovery's before/after comparison."""
    async with session_scope() as db:
        return list((await db.execute(select(
            QqqSpreadSession.id, QqqSpreadSession.status, QqqSpreadSession.updated_at).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.status.in_(EXPIRY_BOOKED)).order_by(QqqSpreadSession.id))).all())


class ShareLiquidationLedgerError(LedgerIncomplete):
    """``expiry_adjustments`` refuses a booked Alpaca share liquidation (more than the
    lot, or an order that is also the app's): every ledger caller still fails closed (a
    LedgerIncomplete); the expiry monitor alerts the real cause at once."""

    def __init__(self, msg: str, session_date: date | None = None,
                 strategy_key: str | None = None):
        super().__init__(msg)
        self.session_date, self.strategy_key = session_date, strategy_key


async def expiry_adjustments(key: str, days: set[date],
                             tagged_ids: set[str] | None = None) -> tuple[dict[str, int], int]:
    """Signed option contracts retired by confirmed broker activities, and QQQ shares
    delivered, for sessions expiring on ``days``. Kept forever: the entry fills stay in
    Alpaca's order history after the contracts expire.

    A SETTLED day whose delivered shares Alpaca liquidated itself (ADR-0022 section 8,
    ``data.expiry.stock_fills`` with source "alpaca_liquidation", booked by
    ``store.book_share_close``) nets those shares back out: the sale is an untagged order
    the app's fills never see. Kill-switch sales ("kill_switch") are tagged app orders the
    ledger already nets, so they are never subtracted. Fails closed (LedgerIncomplete)
    when the recorded sale is larger than the lot, or when a recorded liquidation order
    is also in the app's tagged history (``tagged_ids``): it would count twice."""
    retired: dict[str, int] = {}
    shares = 0
    async with session_scope() as db:
        rows = (await db.execute(select(
            QqqSpreadSession.session_date, QqqSpreadSession.status, QqqSpreadSession.data).where(
            QqqSpreadSession.strategy_key == key,
            QqqSpreadSession.session_date.in_(days)))).all()
    for day, status, data in rows:
        proof = (data or {}).get("expiry") or {}
        if proof.get("status") != "confirmed":
            continue
        lot = int(proof["shares"])
        shares += lot
        for leg in proof["legs"].values():
            qty = int(leg["quantity"]) * (1 if leg["action"] == "BUY" else -1)
            retired[leg["symbol"]] = retired.get(leg["symbol"], 0) + qty
        if status != "settled":
            continue          # only a booked liquidation moves the ledger (QQQ LIVE writes
            #                   stock_fills in the transaction that settles the day)
        sold: dict[str, int] = {}
        for f in proof.get("stock_fills") or []:
            if f.get("source") != "alpaca_liquidation":
                continue
            oid = str(f.get("order_id") or "")
            if tagged_ids and oid in tagged_ids:
                raise ShareLiquidationLedgerError(
                    f"QQQ liquidation order {oid} of {day} is also an app order", day, key)
            sold[oid] = sold.get(oid, 0) + int(f["quantity"])     # one row per order and lot
        total = sum(sold.values())
        if total > abs(lot):
            raise ShareLiquidationLedgerError(f"recorded QQQ liquidation ({total}) of {day} exceeds the "
                                   f"delivered lot ({lot:+d})", day, key)
        shares -= total if lot > 0 else -total
    return retired, shares


_BOOKS_SHARES = ("The app books Alpaca's own trade when it matches exactly; a trade by hand "
                 "isn't booked yet.")


def signed(n: float) -> str:
    return f"{n:+g}" if n else "0"


def shares_advice(shares: int = 0, account: float | None = None) -> str:
    """What to do about delivered QQQ shares. ``shares``: the open days of all QQQ spreads together
    (signed); ``account``: what Alpaca shows for QQQ now, None when that isn't known. The account is
    what counts: one spread's shares can offset another's, and what the user or Alpaca has already
    traded stays on the app's list until it is booked. So a trade is only named when both agree, and
    then with the number for all of them."""
    if account is None:
        return ("The app doesn't trade shares. What is left to buy or sell depends on the whole account, "
                f"also on the other QQQ spread: check Alpaca before you buy or sell any. {_BOOKS_SHARES}")
    if account == 0:
        return ("Alpaca shows no QQQ shares now: there is nothing to buy or sell. The app lists them "
                "until they are booked; a trade by hand isn't booked yet.")
    if account != shares:
        return (f"Alpaca shows {signed(account)} QQQ shares, but the app's open days add up to {signed(shares)}, so the "
                f"app can't say what is left to trade: check Alpaca before you buy or sell any. {_BOOKS_SHARES}")
    do = "Sell" if account > 0 else "Buy back"
    return (f"Alpaca shows {account:+g} QQQ shares in all, and the app doesn't trade them. {do} {abs(account):g} in "
            f"all at Alpaca, unless you have already traded them or an order for them already works there: "
            f"Alpaca may do it itself. {_BOOKS_SHARES}")


def liquidation_note(data: dict) -> str:
    """How a held day began when Alpaca liquidated part of it at 15:45, for the session
    reason: "Alpaca liquidated 61 of 64 at 0.80; 3 " (the caller goes on "held to
    expiry..."). "" when Alpaca liquidated none, or all (nothing was held)."""
    liq = (data or {}).get("broker_liquidation") or {}
    done, held = int(liq.get("qty") or 0), int((data or {}).get("open_qty") or 0)
    if done <= 0 or held <= 0:
        return ""
    debit = liq.get("debit")
    at = f" at {float(debit):.2f}" if debit is not None else ""
    return f"Alpaca liquidated {done} of {done + held}{at}; {held} "


# --- delivered shares closed (ADR-0022 section 8) ---------------------------------
SHARE_CLOSE_SOURCES = {"mixed": "QQQ shares closed partly by the kill switch and partly "
                                "by Alpaca's liquidation",
                       "kill_switch": "QQQ shares sold by the kill switch",
                       "alpaca_liquidation": "QQQ shares liquidated by Alpaca"}


async def book_share_close(sess_id: int, fills: list[dict], source: str,
                           now: datetime) -> tuple[dict, bool]:
    """Close a ``shares_open`` day's delivered-share lot from the fills that sold (or
    covered) it, and settle the day: one compare-and-set transaction (``save`` refuses
    status changes on an expiry-booked row). Returns (row, whether this call booked);
    a row no longer ``shares_open`` is left alone (idempotent).

    ``fills``: ``{order_id, activity_id, quantity (unsigned), price, time, origin,
    broker_reason}``; their quantities must sum exactly to the lot (callers match first;
    anything else raises ValueError and books nothing). They are stored as
    ``data.expiry.stock_fills`` with ``source``: "kill_switch" fills are tagged app orders
    the ledger already nets; "alpaca_liquidation" ones are untagged and the ledger
    subtracts them (PR C). realized_pnl = the legs' booked P&L + the lot's P&L (the
    provisional base is superseded on a shares row)."""
    # Each fill keeps its own source (a mixed close carries both): the ledger subtracts only
    # "alpaca_liquidation" fills, the kill's tagged fills already net through its orders.
    fill_sources = {f.get("source", source) for f in fills}
    if source not in SHARE_CLOSE_SOURCES or not fill_sources <= {"kill_switch",
                                                                 "alpaca_liquidation"}:
        raise ValueError(f"unknown share-close source {source!r}")
    async with session_scope() as db:
        changed = await db.execute(update(QqqSpreadSession).where(
            QqqSpreadSession.id == sess_id, QqqSpreadSession.status == "shares_open"
        ).values(status="settled"))
        row = await db.get(QqqSpreadSession, sess_id)
        if not changed.rowcount:
            return _to_dict(row), False
        data = copy.deepcopy(row.data or {})
        proof = data.get("expiry") or {}
        lot = await db.get(TradeRecord, proof.get("stock_trade_id"))
        if lot is None or lot.status != "open" or lot.symbol != "QQQ":
            raise ValueError("QQQ delivered-share lot is missing or no longer open")
        qty = sum(int(f["quantity"]) for f in fills)
        if not fills or qty != int(lot.quantity or 0) or any(int(f["quantity"]) <= 0 for f in fills):
            raise ValueError(f"share fills ({qty}) do not match the delivered lot ({lot.quantity:g})")
        price = round(sum(int(f["quantity"]) * float(f["price"]) for f in fills) / qty, 4)
        sign = 1 if lot.side == "buy" else -1
        share_pnl = round(sign * (price - float(lot.entry_price or 0)) * qty, 2)
        when = max(_aware(datetime.fromisoformat(f["time"].replace("Z", "+00:00"))) for f in fills)
        lot.status, lot.exit_price, lot.exit_time, lot.pnl = "closed", price, when, share_pnl
        legs = [await db.get(TradeRecord, tid) for tid in (data.get("trade_ids") or {}).values()]
        if any(t is None or t.status != "closed" for t in legs):
            raise ValueError("QQQ leg records are not booked; the share close cannot settle the day")
        # A leg the kill switch closed has no exit price: the shares are sold either way, so
        # the day settles, with its P&L unknown instead of a sum that leaves that leg out.
        unknown = any(t.exit_price is None for t in legs)
        realized = None if unknown else round(sum(t.pnl for t in legs) + share_pnl, 2)
        label = SHARE_CLOSE_SOURCES[source]
        proof["stock_fills"] = [{**f, "source": f.get("source", source)} for f in fills]
        proof["share_close"] = {"source": source, "quantity": qty, "price": price,
                                "pnl": share_pnl, "booked_at": now.astimezone(timezone.utc).isoformat()}
        data["expiry"] = proof
        row.data = data
        row.realized_pnl = realized
        row.reason = (f"{label}: {qty} @ {price:.2f} (P&L ${share_pnl:+,.2f}); "
                      + ("the day's P&L is unknown (a leg closed by the kill switch has no "
                         "price): book it by hand" if unknown else f"P&L ${realized:+,.2f}"))
        await db.flush()
        return _to_dict(row), True
