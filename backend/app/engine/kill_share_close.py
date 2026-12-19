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
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord

logger = logging.getLogger("trading.kill_share_close")

KEY = "qqq_credit_spread"
OPEN_DELAY = timedelta(seconds=5)
DEFERRED = "market closed: will be closed at the open after re-checking the account"
_WORKING = {"new", "accepted", "pending_new", "accepted_for_bidding", "held",
            "partially_filled", "pending_replace", "pending_cancel"}
_lock = asyncio.Lock()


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


async def record_pending(now: datetime | None = None) -> None:
    """Out of hours: remember that the kill wants the delivered shares closed."""
    now = now or _now()
    if (await _state()).get("status") in ("pending", "sending"):
        return
    await _mark({"status": "pending", "requested_at": now.astimezone(timezone.utc).isoformat(),
                 "ref": None, "order_id": None})


async def record_sent(order_id: str, ref: str, now: datetime | None = None) -> None:
    """In hours: the kill sent the share close now (watched by ``cancel_if_alpaca_liquidated``)."""
    now = now or _now()
    await _mark({"status": "sent", "requested_at": now.astimezone(timezone.utc).isoformat(),
                 "ref": ref, "order_id": order_id})


async def _alert(issue: str) -> None:
    lots = await _lots()
    if not lots:
        return
    from app.strategies.qqq_credit_spread import expiry, store
    await expiry._alert_once(store._to_dict(lots[0][0]), issue)


async def execute_pending(now: datetime | None = None) -> str | None:
    """From 09:30:05 ET: send the pending kill share close for min(app lot, account),
    after a fresh position read. Returns what happened (for logs and tests)."""
    now = now or _now()
    from app.strategies.qqq_credit_spread.logic import ET
    plan = _plan(now.astimezone(ET).date())
    if plan is None or not plan.open + OPEN_DELAY <= now < plan.close:
        return None
    async with _lock:
        state = await _state()
        if state.get("status") not in ("pending", "sending"):
            return None
        from app.broker import orders
        from app.broker.ledger import account_positions, app_net_positions
        app_qty = int((await app_net_positions()).get("QQQ", 0))
        acct_qty = int(((await account_positions()).get("QQQ") or {}).get("qty") or 0)
        if app_qty == 0:
            await _mark({"status": "done", "note": "the app holds no QQQ shares"})
            return "nothing_held"
        if acct_qty == 0 or (acct_qty > 0) != (app_qty > 0):
            await _mark({"status": "skipped", "note": f"account holds {acct_qty:+d} QQQ"})
            await _alert(f"kill switch share close at the open: the account holds "
                         f"{acct_qty:+d} QQQ against the app's {app_qty:+d}, so no order was "
                         f"sent (Alpaca may have liquidated them); book or close by hand")
            return "skipped"
        qty = min(abs(app_qty), abs(acct_qty))
        side = "sell" if app_qty > 0 else "buy"
        if not state.get("ref") and await _alpaca_liquidating(side):
            return "waiting_for_alpaca"          # still pending: re-checked next pass
        ref = state.get("ref")
        if not ref:          # kept across a crash mid-send: the retry reuses the client id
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
            if out.get("unknown_state"):
                return "unknown"                         # retried with the same ref
            await _mark({"status": "failed", "note": str(out.get("detail"))})
            await _alert(f"kill switch share close at the open was not sent: "
                         f"{out.get('detail')}; the delivered QQQ lot is still open")
            return "failed"
        await _mark({"status": "sent", "order_id": out.get("order_id"), "qty": qty})
        logger.warning("[KILL-SHARES-AT-OPEN] %s QQQ x%d (ref %s)", side.upper(), qty, ref)
        if qty < abs(app_qty):
            await _alert(f"kill switch share close at the open: the account holds only "
                         f"{abs(acct_qty)} of the app's {abs(app_qty)} QQQ; sent {qty}")
        return "sent"


async def _alpaca_liquidating(side: str) -> bool:
    """A working broker-origin QQQ order on the reducing side: Alpaca is liquidating."""
    from app.broker import alpaca_client as ac
    from app.broker.ledger import _page_orders
    working, _, _ = await _page_orders("open", account_symbol="QQQ")
    return any(o.get("symbol") == "QQQ" and o.get("origin") == "broker"
               and not ac.is_app_owned(o.get("client_order_id")) and o.get("side") == side
               and o.get("order_class") != "mleg" for o in working)


async def cancel_if_alpaca_liquidated(now: datetime | None = None) -> str | None:
    """B: while the kill's share order still works, a broker-origin QQQ sale on the
    reducing side means Alpaca is liquidating the same shares: cancel the app's order."""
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
    since = state.get("requested_at") or datetime.now(timezone.utc).isoformat()
    since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    lot_since = min(datetime.fromisoformat(str(((r.data or {}).get("expiry") or {})
                                               .get("booked_at") or since).replace("Z", "+00:00"))
                    for r, _ in lots)
    broker, _, _ = await _page_orders("all", account_symbol="QQQ",
                                      after=min(since_dt, lot_since).isoformat())
    sales = [o for o in broker if o.get("symbol") == "QQQ" and o.get("origin") == "broker"
             and not ac.is_app_owned(o.get("client_order_id")) and o.get("side") == reduce
             and o.get("order_class") != "mleg"]
    if not sales:
        return None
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


async def run_pass(now: datetime | None = None) -> None:
    """One pass, for the five-minute expiry monitor and the kill's one-shot task."""
    for step in (cancel_if_alpaca_liquidated, execute_pending):
        try:
            await step(now)
        except Exception:  # noqa: BLE001 - one step must not block the other
            logger.exception("Kill share close step %s failed", step.__name__)


async def _at_open() -> None:
    when = next_open()
    if when is None:
        return
    await asyncio.sleep(max(0.0, (when + OPEN_DELAY - _now()).total_seconds()))
    await run_pass()


def schedule_at_open() -> asyncio.Task | None:
    """Fire-and-forget: run the pending close just after the next open. A restart loses
    the task, not the record: the five-minute expiry pass runs it too."""
    try:
        return asyncio.get_running_loop().create_task(_at_open())
    except RuntimeError:
        return None
