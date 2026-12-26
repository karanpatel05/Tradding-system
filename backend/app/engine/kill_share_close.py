"""The kill switch's close of a QQQ pin day's delivered shares, outside and inside market
hours (ADR-0022 sections 8 and 10; the PM's decision on CODE REVIEWER's #168 finding).

A market DAY order sent while the market is closed is queued for the open, and Alpaca's
own forced liquidation of the same shares also runs at the open: both fill and the
account ends up on the other side. So:

A. Out of hours the kill sends NO share order. It records a pending close on each
   ``shares_open`` day (``data.kill_share_close``) and reports that the shares will be
   closed at the open after re-checking the account. From 09:30:05 ET (``OPEN_DELAY``)
   ``execute_pending`` re-reads the account and sends only min(app lot, account
   position), on the reducing side, from the next trading session's open (the market
   calendar rolls weekends and holidays forward); nothing if the account is already flat
   or on the other side (alerted once), and not while Alpaca has a working broker-origin
   QQQ order on the same side (it stays pending and is re-checked next pass). The record survives a restart: the kill's one-shot task
   and the five-minute expiry pass both run it.
B. While an app kill share order is still working, ``cancel_if_alpaca_liquidated``
   cancels it (the app's own order id only) once a broker-origin QQQ sale on the
   reducing side appears, and alerts once.

The sale itself is booked by ``expiry.book_kill_share_sales``. A seconds-wide race at
the open (both filling in the same instant) is accepted as residual.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import weakref
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord

logger = logging.getLogger("trading.kill_share_close")

KEY = "qqq_credit_spread"
OPEN_DELAY = timedelta(seconds=5)
PENDING = "pending until the open"
DEFERRED = ("market closed: the share close is pending until the open and is sent after "
            "re-checking the account")
WAIT_ALERT_AFTER = timedelta(minutes=30)     # a working Alpaca order holding the close back
_WORKING = {"new", "accepted", "pending_new", "accepted_for_bidding", "held",
            "partially_filled", "pending_replace", "pending_cancel"}
_task: asyncio.Task | None = None            # keep a reference: a bare task can be collected
_locks = weakref.WeakKeyDictionary()


def lock() -> asyncio.Lock:
    """The one-sender lock for the delivered lot's close: execute_pending and the kill's
    delivered-lot branch (orders._close_delivered_lot) hold it. One per event loop."""
    loop = asyncio.get_running_loop()
    held = _locks.get(loop)
    if held is None:
        held = _locks[loop] = asyncio.Lock()
    return held


def _now() -> datetime:
    from app.broker.ledger import _now as ledger_now
    return ledger_now()


def _plan(d: date):
    from app.strategies.qqq_credit_spread import logic as L
    return L.session_plan(d)


def market_open(now: datetime | None = None) -> bool:
    """Inside today's regular session (09:30 until the close, 13:00 on half days)."""
    now = (now or _now()).astimezone(timezone.utc)
    from app.strategies.qqq_credit_spread.logic import ET
    plan = _plan(now.astimezone(ET).date())
    return plan is not None and plan.open <= now < plan.close


def can_send_now(now: datetime | None = None) -> bool:
    """From the open + ``OPEN_DELAY`` until the close: a delivered-share close may be sent.
    Before it (out of hours, or 09:30:00-09:30:04) it is recorded as pending instead."""
    now = (now or _now()).astimezone(timezone.utc)
    from app.strategies.qqq_credit_spread.logic import ET
    plan = _plan(now.astimezone(ET).date())
    return plan is not None and plan.open + OPEN_DELAY <= now < plan.close


def next_open(now: datetime | None = None) -> datetime | None:
    """The next regular-session open strictly after ``now`` (None past the calendar)."""
    now = (now or _now()).astimezone(timezone.utc)
    from app.strategies.qqq_credit_spread.logic import ET
    day = now.astimezone(ET).date()
    for i in range(14):
        plan = _plan(day + timedelta(days=i))
        if plan is not None and plan.open > now:
            return plan.open
    return None


async def _lots() -> list[tuple[QqqSpreadSession, TradeRecord]]:
    """``shares_open`` days with their open delivered-share lot (oldest first)."""
    async with session_scope() as db:
        rows = (await db.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == KEY, QqqSpreadSession.status == "shares_open"
        ).order_by(QqqSpreadSession.session_date))).scalars().all()
        out = []
        for r in rows:
            lot = await db.get(TradeRecord, ((r.data or {}).get("expiry") or {}).get("stock_trade_id"))
            if lot is not None and lot.status == "open" and lot.symbol == "QQQ":
                out.append((r, lot))
        return out


async def has_delivered_lot() -> bool:
    return bool(await _lots())


async def _mark(update: dict, *, only: set[str] | None = None) -> None:
    """Merge ``update`` into ``data.kill_share_close`` of every shares_open day (only
    those whose current status is in ``only``, when given)."""
    async with session_scope() as db:
        rows = (await db.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key == KEY,
            QqqSpreadSession.status == "shares_open"))).scalars().all()
        for r in rows:
            data = copy.deepcopy(r.data or {})
            cur = data.get("kill_share_close") or {}
            if only is not None and cur.get("status") not in only:
                continue
            data["kill_share_close"] = {**cur, **update}
            r.data = data


async def _state() -> dict:
    """The kill share close of the oldest shares_open day (all carry the same)."""
    lots = await _lots()
    return ((lots[0][0].data or {}).get("kill_share_close") or {}) if lots else {}


async def record_pending(now: datetime | None = None) -> bool:
    """Out of hours: remember that the kill wants the delivered shares closed, and alert
    once that the close is pending until the open. A close already pending or being sent
    is left as it is. Returns whether this call recorded it."""
    now = now or _now()
    if (await _state()).get("status") in ("pending", "sending"):
        return False
    at = now.astimezone(timezone.utc).isoformat()
    await _mark({"status": "pending", "requested_at": at, "ref": None, "order_id": None,
                 "waiting_since": None, "retry_since": None})
    try:      # recorded either way: an alert failure must not read as "not recorded"
        await _alert(f"kill switch ({at[:16]} UTC): the delivered QQQ shares' close is pending "
                     f"until the open; it is sent then for what the account still holds")
    except Exception:  # noqa: BLE001
        logger.exception("Kill share close pending alert failed")
    return True


async def record_sent(order_id: str, ref: str, now: datetime | None = None) -> None:
    """In hours: the kill sent the share close now (watched by ``cancel_if_alpaca_liquidated``)."""
    now = now or _now()
    await _mark({"status": "sent", "requested_at": now.astimezone(timezone.utc).isoformat(),
                 "sent_at": now.astimezone(timezone.utc).isoformat(),
                 "ref": ref, "order_id": order_id})


def _blocked() -> str | None:
    """Why no order may be sent now (the same gates as flatten_all), or None."""
    from app.broker import alpaca_client as ac
    from app.broker import orders
    from app.config import get_settings
    if not get_settings().enable_live_orders:
        return "live orders are off (ENABLE_LIVE_ORDERS)"
    if not ac.configured():
        return "Alpaca is not configured"
    for check in (orders._observer_blocked, orders._paper_lock_blocked):
        if (blocked := check()) is not None:
            return str(blocked.get("detail") or "order sending is blocked")
    return None


async def _alert(issue: str) -> None:
    lots = await _lots()
    if not lots:
        return
    from app.strategies.qqq_credit_spread import expiry, store
    await expiry._alert_once(store._to_dict(lots[0][0]), issue)


async def _lookup_ref(ref: str) -> dict | None:
    """The order Alpaca holds under this ref's client id, or None if none landed."""
    from app.broker import alpaca_client as ac
    from app.broker.alpaca_client import AlpacaError
    try:
        return await ac.request("GET", "/v2/orders:by_client_order_id",
                                params={"client_order_id": ac.tag(ref)}) or None
    except AlpacaError as exc:
        if exc.status == 404:
            return None
        raise


async def order_working(order_id: str | None) -> bool:
    """Whether the app's kill share order still works (unknown counts as working)."""
    if not order_id:
        return False
    from app.broker import alpaca_client as ac
    try:
        o = await ac.request("GET", f"/v2/orders/{order_id}") or {}
    except Exception:  # noqa: BLE001 - unknown: never send beside it
        return True
    return o.get("status") in _WORKING


async def _retrying(state: dict, now: datetime, why: str) -> str:
    """A send that must be retried (rate limit, unknown state, lookup failure): retried
    every pass with the same ref; one alert once it has lasted ``WAIT_ALERT_AFTER``."""
    since = state.get("retry_since")
    if not since:
        await _mark({"retry_since": now.astimezone(timezone.utc).isoformat()})
    elif now - datetime.fromisoformat(since) >= WAIT_ALERT_AFTER:
        await _alert(f"kill switch share close (kill {str(state.get('requested_at'))[:16]} "
                     f"UTC) still not sent after 30 minutes: {why}; check the account")
    return "retry"


async def execute_pending(now: datetime | None = None) -> str | None:
    """From 09:30:05 ET: send the pending kill share close for min(app lot, account),
    after a fresh position read. Returns what happened (for logs and tests)."""
    now = now or _now()
    if not can_send_now(now):
        return None
    async with lock():
        state = await _state()
        if state.get("status") not in ("pending", "sending"):
            return None
        if (why := _blocked()) is not None:
            await _alert(f"kill switch share close at the open not sent: {why}; it stays "
                         f"pending")
            return "blocked"
        from app.broker import orders
        from app.broker.ledger import account_positions, app_net_positions
        ref = state.get("ref")
        if ref:
            # A retry: did the earlier POST land? Never send beside it.
            try:
                landed = await _lookup_ref(ref)
            except Exception as exc:  # noqa: BLE001
                return await _retrying(state, now, f"order lookup failed ({exc})")
            if landed:
                filled = float(landed.get("filled_qty") or 0)
                if landed.get("status") in _WORKING or filled > 0:
                    await _mark({"status": "sent", "order_id": str(landed.get("id") or ""),
                                 "sent_at": now.astimezone(timezone.utc).isoformat(),
                                 "retry_since": None})
                    return "sent"
                ref = None                       # it ended unfilled: a new ref below
                await _mark({"status": "pending", "ref": None})
        app_qty = int((await app_net_positions()).get("QQQ", 0))
        acct_qty = int(((await account_positions()).get("QQQ") or {}).get("qty") or 0)
        if app_qty == 0:
            await _mark({"status": "done", "note": "the app holds no QQQ shares"})
            return "nothing_held"
        if acct_qty == 0 or (acct_qty > 0) != (app_qty > 0):
            await _mark({"status": "skipped", "note": f"account holds {acct_qty:+d} QQQ"})
            await _alert(f"kill switch share close at the open: the account holds "
                         f"{acct_qty:+d} QQQ against the app's {app_qty:+d}, so no order was "
                         f"sent; if Alpaca liquidated them the expiry pass books it, "
                         f"otherwise book or close by hand")
            return "skipped"
        qty = min(abs(app_qty), abs(acct_qty))
        side = "sell" if app_qty > 0 else "buy"
        if await _alpaca_liquidating(side):
            since = state.get("waiting_since")
            if not since:
                await _mark({"waiting_since": now.astimezone(timezone.utc).isoformat()})
            elif now - datetime.fromisoformat(since) >= WAIT_ALERT_AFTER:
                await _alert(f"kill switch share close (kill {str(state.get('requested_at'))[:16]} "
                             f"UTC) is still waiting: Alpaca has a working order for the "
                             f"delivered QQQ shares; check the account")
            return "waiting_for_alpaca"          # still pending: re-checked next pass
        if state.get("waiting_since"):
            await _mark({"waiting_since": None})
        if not ref:          # persisted BEFORE the send: a retry reuses the client id
            from app.engine.order_store import record_intent
            ref = await record_intent("", "QQQ", "exit_long" if app_qty > 0 else "exit_short", qty)
            await _mark({"status": "sending", "ref": ref}, only={"pending"})
        try:
            out = await orders._transmit(orders._market_body("QQQ", qty, side), ref,
                                         f"KILL SHARES AT OPEN {side.upper()} QQQ")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Kill share close at the open failed")
            await _alert(f"kill switch share close at the open failed: {exc}; retrying")
            return "failed"
        if not out.get("transmitted"):
            if out.get("unarmed"):
                # The process is shutting down (ADR-0029): nothing was sent and nothing is
                # wrong with the close. It stays "pending" or "sending"; the next start sends it.
                return "blocked"
            if out.get("unknown_state") or out.get("http_status") == 429:
                return await _retrying(state, now, str(out.get("detail")))
            await _mark({"status": "failed", "note": str(out.get("detail"))})
            await _alert(f"kill switch share close at the open was not sent: "
                         f"{out.get('detail')}; the delivered QQQ lot is still open")
            return "failed"
        await _mark({"status": "sent", "order_id": out.get("order_id"), "qty": qty,
                     "sent_at": now.astimezone(timezone.utc).isoformat(), "retry_since": None})
        logger.warning("[KILL-SHARES-AT-OPEN] %s QQQ x%d (ref %s)", side.upper(), qty, ref)
        if qty < abs(app_qty):
            await _alert(f"kill switch share close at the open: the account holds only "
                         f"{abs(acct_qty)} of the app's {abs(app_qty)} QQQ; sent {qty}")
        return "sent"


def _broker_reducing(o: dict, side: str) -> bool:
    from app.broker import alpaca_client as ac
    return (o.get("symbol") == "QQQ" and o.get("origin") == "broker" and o.get("side") == side
            and not ac.is_app_owned(o.get("client_order_id")) and o.get("order_class") != "mleg")


def _live(o: dict) -> bool:
    """Filled (any quantity) or still working; a canceled/expired/rejected order with no
    fill is not a liquidation."""
    return float(o.get("filled_qty") or 0) > 0 or o.get("status") in _WORKING


async def _alpaca_liquidating(side: str) -> bool:
    """A WORKING broker-origin QQQ order on the reducing side: Alpaca is liquidating."""
    from app.broker.ledger import _page_orders
    working, _, _ = await _page_orders("open", account_symbol="QQQ")
    return any(_broker_reducing(o, side) and o.get("status") in _WORKING for o in working)


async def cancel_if_alpaca_liquidated(now: datetime | None = None) -> str | None:
    """B: while the kill's share order still works, a broker-origin QQQ order on the
    reducing side for these lots, still working or filled after the kill's order went out
    (whenever it was submitted), means Alpaca is liquidating the same shares: cancel the
    app's order (its own id only) and alert once."""
    state = await _state()
    oid = state.get("order_id")
    if state.get("status") != "sent" or not oid:
        return None
    from app.broker import alpaca_client as ac
    from app.broker.ledger import _page_orders
    order = await ac.request("GET", f"/v2/orders/{oid}") or {}
    if order.get("status") not in _WORKING:
        return None
    lots = await _lots()
    if not lots:
        return None
    reduce = "sell" if lots[0][1].side == "buy" else "buy"
    # Since the lots were delivered (booked): any liquidation of these shares is later.
    since = min(datetime.fromisoformat(str(((r.data or {}).get("expiry") or {}).get("booked_at")
                                           or state.get("requested_at")).replace("Z", "+00:00"))
                for r, _ in lots)
    broker, _, _ = await _page_orders("all", account_symbol="QQQ", after=since.isoformat())
    sent = order.get("submitted_at") or state.get("sent_at")
    sent_dt = datetime.fromisoformat(str(sent).replace("Z", "+00:00")) if sent else since

    def counts(o: dict) -> bool:
        # Working, or filled after the kill order went out. A sale that had already
        # finished before it was in the account read the kill sent its order from.
        if o.get("status") in _WORKING:
            return True
        done = o.get("filled_at") or o.get("updated_at")
        return (float(o.get("filled_qty") or 0) > 0 and done is not None
                and datetime.fromisoformat(str(done).replace("Z", "+00:00")) > sent_dt)
    sales = [o for o in broker if _broker_reducing(o, reduce) and counts(o)]
    if not sales:
        return None
    from app.broker import orders as orders_mod
    for check in (orders_mod._observer_blocked, orders_mod._paper_lock_blocked):
        if (blocked := check()) is not None:     # a cancel is a write: the trader only
            await _alert(f"Alpaca is liquidating the delivered QQQ shares while the kill "
                         f"switch's order {oid} still works, but this process may not cancel "
                         f"it ({blocked.get('detail')}); check the account now")
            return "blocked"
    try:
        await ac.request("DELETE", f"/v2/orders/{oid}", write=True)
    except Exception as exc:  # noqa: BLE001
        await _alert(f"Alpaca is liquidating the delivered QQQ shares but the kill switch's "
                     f"order {oid} could not be canceled ({exc}); check the account now")
        return "cancel_failed"
    await _mark({"status": "canceled", "note": "Alpaca liquidated the shares"})
    await _alert(f"Alpaca is liquidating the delivered QQQ shares: canceled the kill "
                 f"switch's still-working order {oid} so they aren't closed twice")
    return "canceled"


async def run_pass(now: datetime | None = None, *, book_first: bool = False) -> None:
    """One pass. The five-minute expiry pass calls it after its booking steps;
    ``book_first`` runs them here (the one-shot at the open), so a liquidation Alpaca
    already made is booked before the close is decided."""
    if book_first:
        from app.strategies.qqq_credit_spread import expiry
        for book in (getattr(expiry, "book_alpaca_share_liquidations", None),
                     expiry.book_kill_share_sales):
            if book is None:
                continue
            try:
                await book(now)
            except Exception:  # noqa: BLE001
                logger.exception("Booking before the kill share close failed")
    for step in (cancel_if_alpaca_liquidated, execute_pending):
        try:
            await step(now)
        except Exception:  # noqa: BLE001 - one step must not block the other
            logger.exception("Kill share close step %s failed", step.__name__)


def _send_time(now: datetime | None = None) -> datetime | None:
    """Today's open + OPEN_DELAY if today's session is still running (now, if already
    past it), else the next session's."""
    now = (now or _now()).astimezone(timezone.utc)
    from app.strategies.qqq_credit_spread.logic import ET
    plan = _plan(now.astimezone(ET).date())
    if plan is not None and now < plan.close:
        return max(plan.open + OPEN_DELAY, now)
    nxt = next_open(now)
    return nxt + OPEN_DELAY if nxt else None


async def _at_open() -> None:
    when = _send_time()
    if when is None:
        return
    await asyncio.sleep(max(0.0, (when - _now()).total_seconds()))
    await run_pass(book_first=True)


def schedule_at_open() -> asyncio.Task | None:
    """Fire-and-forget: run the pending close just after the next open (a reference is
    kept). A restart loses the task, not the record: ``rearm`` at startup and the
    five-minute expiry pass run it too."""
    global _task
    if _task is not None and not _task.done():
        return _task
    try:
        _task = asyncio.get_running_loop().create_task(_at_open())
    except RuntimeError:
        return None
    return _task


async def shutdown() -> None:
    """App shutdown: end the open's one-shot before this process gives up trading. The
    record stays, and ``rearm`` picks it up at the next start."""
    task = _task
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        return
    task.cancel()
    await asyncio.wait({task}, timeout=10.0)


async def rearm() -> None:
    """At startup: re-arm the open's one-shot for a close still pending or being sent."""
    try:
        if (await _state()).get("status") in ("pending", "sending"):
            schedule_at_open()
    except Exception:  # noqa: BLE001 - startup must not fail on this
        logger.exception("Re-arming the kill share close at the open failed")
