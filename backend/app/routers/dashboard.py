"""Market data and Alpaca account views."""

from __future__ import annotations

import logging
from datetime import date

from fastapi import APIRouter, HTTPException, Query

from app.services.chart_data import ChartDataError, get_bars, get_quotes, preview_bars, saved_minutes
from app.engine.execution import flatten_all
from app.engine.manager import engine_manager
from app.engine.worker import close_open_trades
from app.broker.account import balances as get_account_summary, positions as get_positions
from app.services.alpaca_status import alpaca_ready_cached
from app.services.market import get_market_overview, get_market_status

logger = logging.getLogger("trading.dashboard")

router = APIRouter(prefix="/api", tags=["dashboard"])

RECHECK_WAIT = 5.0          # s the kill's reply waits for the records' re-check (retried later)


@router.get("/market/status")
async def market_status() -> dict:
    """Ungated live open/closed indicator."""
    return get_market_status()


@router.get("/market/overview")
async def market_overview() -> dict:
    """Return index ETF quotes."""
    return await get_market_overview()


@router.get("/market/bars")
async def market_bars(symbol: str, interval: str = "5m", recover: bool = False) -> dict:
    """Candle history for the Chart screen (1m, 5m, 15m or 1d). Empty with a note when
    the feed has nothing; the frontend then falls back to labelled sample data."""
    try:
        return await get_bars(symbol, interval, recover=recover)
    except ChartDataError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/market/bars/preview")
async def market_bars_preview(symbol: str, interval: str = "5m") -> dict:
    """Recent intraday candles from the local regular-session archive."""
    try:
        return await preview_bars(symbol, interval)
    except ChartDataError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/market/quotes")
async def market_quotes(symbols: str) -> dict:
    """Watchlist quotes: last price and change from the previous close."""
    try:
        return await get_quotes(symbols)
    except ChartDataError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/market/minutes")
async def market_minutes(symbol: str, day: date | None = None) -> dict:
    try:
        return await saved_minutes(symbol, day)
    except ChartDataError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/positions")
async def positions() -> dict:
    """The app's positions at Alpaca. ``positions`` is null, with a ``note``, when they can't
    be read: an empty list always means that they were read and nothing is held."""
    if not alpaca_ready_cached():
        return {"positions": None, "note": "Alpaca not connected."}
    out: list[dict] = []
    try:
        read = await get_positions()
        if read.positions is None:
            return {"positions": None, "note": read.note}
        for p in read.positions:
            out.append({
                "account": p.account,
                "symbol": p.symbol,
                "quantity": _num(p.quantity),
                "instrument_type": p.instrument_type,
                "average_open_price": _num(p.avg_price),
                "close_price": None,
            })
    except Exception as exc:  # noqa: BLE001
        logger.warning("Position fetch failed: %s", exc)
        return {"positions": None, "note": "Position feed temporarily unavailable."}
    return {"positions": out, "note": read.note}


@router.get("/account")
async def account() -> dict:
    """Alpaca paper account summary (shared account). Degrades gracefully."""
    if not alpaca_ready_cached():
        return {"account": {}, "note": "Alpaca not connected."}
    try:
        summary = await get_account_summary()
        return {"account": summary,
                "note": None if summary else "Account feed temporarily unavailable."}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Account summary fetch failed: %s", exc)
        return {"account": {}, "note": "Account feed temporarily unavailable."}


def _now_et():
    from datetime import datetime
    from app.strategies.qqq_credit_spread import logic as L
    return datetime.now(L.ET)


# Range-edge's switch reads this line and refuses while it is missing.
EMERGENCY_STOP_REMOVED = True
EMERGENCY_STOP_GONE = ("Emergency stop was removed. Pause the strategy here, then close its position "
                       "at Alpaca.")


@router.post("/kill")
async def emergency_stop_gone() -> None:
    """The user closes at Alpaca (their decision of 2026-12-27). Whoever still calls this, an old page
    or a script, is told so. It does nothing else: no order, no pause, no record."""
    logger.warning("POST /api/kill was called; it does nothing any more")
    raise HTTPException(status_code=410, detail=EMERGENCY_STOP_GONE)


async def kill_switch() -> dict:
    """What a press of Emergency stop did. NOT REACHABLE: no route and no code calls it. It stays
    until what finishes days from earlier presses is removed too, and their tests press it here.

    Immediately cancel all strategy workers and flatten all positions.

    Idempotent and partial-failure-aware (see EngineManager.kill_all). Returns a
    structured report so the UI can show whether exposure actually reached zero.
    """
    from app.engine import order_arming
    if (why := order_arming.block_reason()) is not None:
        return await _kill_nothing_sent(why)
    pressed_at = _now_et()                     # KH2 decides from when Kill was pressed
    report = await engine_manager.kill_all(flatten=flatten_all)
    # The workers are cancelled: end any saved entry wait now, before the ledger reads
    # below, so an error there can't leave a wait that a later Start would resume.
    await _end_entry_waits()
    # Persist "stopped" now, before anything slow (the K1 follow-up below can take tens of
    # seconds): a restart in that window must not auto-resume a killed strategy.
    try:
        stopped = await _mark_strategies_stopped()
    except Exception:  # noqa: BLE001 - e.g. a locked DB: the rest of the kill still runs
        logger.exception("Kill switch: marking the strategies stopped failed")
        stopped = None
        await _stop_mark_failed()
    danger: list[str] = []
    if not report.fully_flat:           # before anything slow: a short left without its long
        from app.engine.kill_exposure import check_and_alert
        danger = await check_and_alert()
    # Workers are awaited-to-cancellation inside kill_all, so no live worker can
    # re-open a trade here. Close the ledger so the dashboard (which reads open
    # TradeRecords) actually goes flat — broker flatten alone leaves paper-mode
    # positions, and the ledger row, standing.
    ledger: dict = {}
    held = await _index_legs_still_held(check_orders=not report.fully_flat, all_held=ledger)
    # Every symbol still in the app ledger (None: unknown, or a stand-in that doesn't fill
    # it): option legs held past the close stay open only while the ledger holds them.
    ledger_held = ledger.get("symbols")
    # A late fill can first appear in this second ledger read. A physically
    # delivered SPY option still held by the app cannot be reported flat.
    if report.flatten_ok:
        from app.broker.orders import parse_occ, transmitted_open_trades
        evidence = held if held is not None else await transmitted_open_trades()
        spy_legs = sorted(sym for sym in evidence if (occ := parse_occ(sym)) and occ[0] == "SPY")
        if spy_legs:
            report.flatten_ok = False
            state = "still held" if held is not None else "broker state unavailable"
            report.flatten_error = f"Flatten incomplete: SPY options {state}: {', '.join(spy_legs)}"
    # The kill switch sells a QQQ pin day's delivered shares (ADR-0022): book that sale
    # now, before the ledger close below, so the day settles with its real P&L. A sale
    # still queued (out of hours) or partial is retried by the expiry pass.
    # Alpaca's matcher first: a lot Alpaca partly liquidated before the kill closes exactly
    # with the kill's part as one booking (the user's 12-19 decision), so the kill matcher
    # never alerts "N still open" for shares Alpaca already sold.
    try:
        from app.strategies.qqq_credit_spread import expiry as qqq_expiry
        books = (qqq_expiry.book_alpaca_share_liquidations, qqq_expiry.book_kill_share_sales)
    except Exception:  # noqa: BLE001 - booking must never break the kill switch
        logger.exception("QQQ share-close booking unavailable; the expiry pass retries")
        books = ()
    for book in books:
        try:
            await book()
        except Exception:  # noqa: BLE001 - booking must never break the kill switch
            logger.exception("QQQ share-close booking failed; the expiry pass retries")
    # K1 (same pattern as ADR-0017's _end_entry_waits above; state-machine row K1):
    # each strategy reconciles what the flatten left (its own close orders cancelled
    # or booked at their fill), before the ledger rows are closed below. Problems go into
    # the reply now; a second pass a minute later alerts what is still unresolved.
    from app.engine import kill_followup
    try:
        followup = await kill_followup.first_pass()
    except Exception:  # noqa: BLE001 - never break the kill switch
        logger.exception("Kill follow-up failed to run")
        followup = kill_followup.could_not_run()
    followup = [(line, True) for line in danger] + followup
    # Out of hours the delivered-share close waits for the open (ADR-0022, the PM's 12-18
    # decision): run it just after the open; the five-minute expiry pass runs it too.
    try:
        from app.engine import kill_share_close
        if (await kill_share_close._state()).get("status") in ("pending", "sending"):
            kill_share_close.schedule_at_open()
    except Exception:  # noqa: BLE001 - never break the kill switch
        logger.exception("Scheduling the kill's share close at the open failed")
    try:
        # ADR-0022 KH2: a kill between the bell and 16:04 stopped the QQQ worker before
        # its 16:04 classification: schedule that one call for this evening.
        from app.strategies.registry import get_strategy
        qqq = get_strategy("qqq_credit_spread")
        if qqq is not None:
            await qqq.schedule_kill_classification(pressed_at)
    except Exception:  # noqa: BLE001 - never break the kill switch
        logger.exception("QQQ 16:04 classification after the kill could not be scheduled")
    result = report.to_dict()
    result["followup"] = [line for line, _ in followup]
    result["followup_alerted"] = [alerted for _, alerted in followup]   # parallel
    result["followup_recheck"] = kill_followup.second_pass_pending()   # +60 s re-check
    result["trades_closed"] = await close_open_trades(keep_index_symbols=held,
                                                      ledger_held=ledger_held)
    try:        # a leg Alpaca liquidated itself whose other leg this kill just closed
        from app.engine.kill_records import recheck_within
        result["trades_closed"] += await recheck_within(RECHECK_WAIT)
    except Exception:  # noqa: BLE001 - the +60 s and five-minute passes retry
        logger.exception("Kill records re-check failed")
    result["strategies_stopped"] = stopped
    return result


async def _kill_nothing_sent(why: str) -> dict:
    """Kill in a process that can't send orders (ADR-0029): say so, never flat or partly
    done, and leave every record alone - closing them would only hide what is still held."""
    report = await engine_manager.kill_all(flatten=flatten_all)      # refuses, says why
    logger.error("KILL SWITCH: nothing was sent: %s", why)
    return {**report.to_dict(), "nothing_sent": why, "fully_flat": False, "followup": [],
            "followup_alerted": [], "followup_recheck": False, "trades_closed": 0,
            "strategies_stopped": []}


async def _stop_mark_failed() -> None:
    """The kill flattened but couldn't persist "stopped": a restart could resume a killed
    strategy. Alert first, then journal in the background (the same DB lock may make the
    journal write wait): never raising, never delaying the rest of the kill."""
    message = ("Kill switch: the strategies could not be marked stopped (the database "
               "failed). Positions were flattened; stop each strategy again before any "
               "restart, or it may resume, and re-check the positions at the broker (the "
               "follow-up's re-check may not run).")
    try:
        from app.engine import kill_followup
        kill_followup._alert_soon(message, {"stage": "mark_stopped"})
    except Exception:  # noqa: BLE001
        logger.exception("Kill switch: the stop-mark alert failed")
    try:
        import asyncio as _asyncio

        from app.engine import kill_followup
        from app.services.journal import log_event
        task = _asyncio.get_running_loop().create_task(
            log_event(message, level="error", category="system"))
        kill_followup._bg.add(task)
        task.add_done_callback(kill_followup._bg.discard)
    except Exception:  # noqa: BLE001
        logger.exception("journal write failed")


async def _end_entry_waits() -> None:
    """A killed worker may have been waiting at its entry signal for clean data: end
    that wait (skipped, no order was sent) so a later Start does not resume it."""
    from app.strategies.registry import list_strategies
    for strat in list_strategies():
        if not hasattr(strat, "end_entry_wait"):
            continue
        try:
            await strat.end_entry_wait("kill switch during the entry wait (no order was sent)")
        except Exception:  # noqa: BLE001 - one strategy must not block the others
            logger.exception("Ending the entry wait failed for %s", strat.key)
            try:            # the DB that failed the hook may fail this write too: never raise
                from app.services.journal import log_event
                await log_event("Could not end the saved entry wait; check the session "
                                "before starting again", level="error", category="system",
                                strategy_key=strat.key)
            except Exception:  # noqa: BLE001
                logger.exception("journal write failed for %s", strat.key)


async def _index_legs_still_held(*, check_orders: bool = False,
                                 all_held: dict | None = None) -> set[str] | None:
    """Guarded option legs still held by the app, including pending orders after a
    partial kill. On an unreadable broker keep every transmitted guarded leg open.
    ``all_held``, when given, receives every held symbol (or None) under "symbols"."""
    held = await _ledger_still_held(check_orders=check_orders)
    if all_held is not None:
        # Before Alpaca's own expiration closes: a leg Alpaca liquidated at 15:45 stays
        # "held" here, so its record stays open for the reconciler to book (ADR-0022 §3).
        all_held["symbols"] = (await _ledger_still_held(check_orders=check_orders,
                                                        apply_broker_closes=False)
                               if held is not None else None)
        if all_held["symbols"] is not None:
            try:        # a leg the order history doesn't show at all is not proven closed
                from app.engine.kill_records import unproven_legs
                all_held["symbols"] |= await unproven_legs()
            except Exception:  # noqa: BLE001 - unreadable: keep them open
                all_held["symbols"] = None
    from app.broker.orders import is_guarded_option
    return None if held is None else {sym for sym in held if is_guarded_option(sym)}


async def _ledger_still_held(*, check_orders: bool = False,
                             apply_broker_closes: bool = True) -> set[str] | None:
    """Every symbol the app ledger still holds (or has a pending order for) after the
    kill's flatten; None when it can't be read."""
    from app.broker import alpaca_client as ac
    from app.broker.ledger import app_net_positions, app_open_orders
    if not ac.configured():
        return None
    try:
        held = set(await app_net_positions(apply_broker_closes=apply_broker_closes))
        if check_orders:
            pending, _ = await app_open_orders()
            for order in pending:
                held.update(ac.occ_unpadded(leg.get("symbol") or "")
                            for leg in [order, *(order.get("legs") or [])])
    except Exception:  # noqa: BLE001 - unreadable: keep them open
        return None
    return held


async def _mark_strategies_stopped() -> list[str]:
    """The kill switch STOPS strategies: persist status "stopped" so the boot-time
    auto-resume (which restarts scanning/active/paused rows) does not bring a killed
    strategy back after the next process restart."""
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models import StrategyState
    async with session_scope() as session:
        rows = (await session.execute(select(StrategyState).where(
            StrategyState.status.in_(("scanning", "active", "paused", "exiting"))))).scalars().all()
        for st in rows:
            st.status = "stopped"
        return [st.key for st in rows]


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _num_or_none(value) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def order_label(o: dict) -> str:
    """A short human label for one of the app's orders: "iron fly open", "spread close",
    "stop", or the side and intent for a single leg."""
    legs = o.get("legs") or []
    kind = (o.get("type") or o.get("order_type") or "").lower()
    if kind in ("stop", "stop_limit", "trailing_stop"):
        return "stop"
    intents = [str(l.get("position_intent") or "") for l in legs] or \
        [str(o.get("position_intent") or "")]
    action = ("open" if any(i.endswith("_to_open") for i in intents)
              else "close" if any(i.endswith("_to_close") for i in intents) else "order")
    if o.get("order_class") == "mleg" or len(legs) > 1:
        shape = {4: "iron fly", 2: "spread"}.get(len(legs), f"{len(legs)}-leg")
        return f"{shape} {action}"
    side = (o.get("side") or "").lower()
    return f"{side} {action}".strip()


@router.get("/orders/today")
async def orders_today() -> dict:
    """Today's app orders (New York date), newest first: when, which strategy, what,
    quantity, price (the average fill once filled, else the limit or stop) and status.
    Read-only, from the ledger's cached order history; only the app's tagged orders."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from app.broker.ledger import app_orders
    from app.services.fee_actuals import strategy_of_client_id
    from app.services.strategy_summary import today_et
    if not alpaca_ready_cached():
        raise HTTPException(status_code=503, detail="Alpaca not connected.")
    today = today_et()
    ny = ZoneInfo("America/New_York")
    try:
        rows = await app_orders("all")
    except Exception as exc:  # noqa: BLE001 - a read-only view: report, never 500
        logger.warning("Today's orders read failed: %r", exc)
        raise HTTPException(status_code=503, detail="Alpaca orders unavailable") from exc
    out = []
    for o in rows:
        raw = o.get("submitted_at") or o.get("created_at")
        try:
            at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at.astimezone(ny).date() != today:
            continue
        filled = _num_or_none(o.get("filled_avg_price"))
        out.append({
            "at": at.isoformat(),
            "strategy_key": strategy_of_client_id(o.get("client_order_id")),
            "label": order_label(o),
            "qty": int(_num_or_none(o.get("qty")) or 0),
            "filled_qty": int(_num_or_none(o.get("filled_qty")) or 0),
            "price": filled if filled is not None else (
                _num_or_none(o.get("limit_price")) if o.get("limit_price") is not None
                else _num_or_none(o.get("stop_price"))),
            "price_kind": ("fill" if filled is not None else "limit"
                           if o.get("limit_price") is not None else "stop"
                           if o.get("stop_price") is not None else None),
            "status": o.get("status"),
        })
    return {"date": today.isoformat(), "orders": out}


@router.get("/orders/latency")
async def order_latency(limit: int = 50) -> dict:
    """Read-only order-execution timings (ADR-0010 task 1): the last orders the app sent
    with each stage's duration, per strategy/intent percentiles, and per-endpoint Alpaca
    HTTP timings. In memory since the process started; nothing is sent to Alpaca."""
    from app.broker import latency, trade_stream
    out = latency.snapshot(limit=max(0, min(int(limit), latency.MAX_ORDERS)))
    stream = trade_stream.current()
    out["stream"] = stream.status() if stream is not None else {"connected": False,
                                                                "started": False}
    return out


@router.get("/account/activities")
async def account_activities(day: date = Query(..., alias="date"),
                             types: str = Query(default="FILL,FEE", max_length=64)) -> dict:
    """Read-only Alpaca paper account activities for one effective date (default FILL
    and FEE). Account identifiers are never included. 503 when Alpaca can't be read."""
    from app.broker import activities
    wanted = tuple(t.strip().upper() for t in types.split(",") if t.strip())
    if not wanted or any(not t.isalpha() or len(t) > 8 for t in wanted):
        raise HTTPException(status_code=422, detail="types must be activity type codes, e.g. FILL,FEE")
    if not alpaca_ready_cached():
        raise HTTPException(status_code=503, detail="Alpaca not connected.")
    try:
        rows = await activities.account_activities(wanted, on=day)
    except Exception as exc:  # noqa: BLE001 - read-only view: report, never 500
        logger.warning("Account activities read failed: %r", exc)
        raise HTTPException(status_code=503, detail="Alpaca activities unavailable") from exc
    return {"date": day.isoformat(), "types": list(wanted),
            "activities": [activities.public(r) for r in rows]}
