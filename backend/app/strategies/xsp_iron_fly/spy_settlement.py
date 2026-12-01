"""Book physical SPY expiration only from broker evidence for the strategy's remaining legs."""
from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import datetime, timedelta
from math import isclose
from zoneinfo import ZoneInfo

from app.strategies.xsp_iron_fly import store
from app.strategies.xsp_iron_fly.logic import option_premium_cash

logger = logging.getLogger("trading.spy_expiry")
ET = ZoneInfo("America/New_York")


def uses_broker_expiry(session: dict) -> bool:
    return (session.get("reconciliation") or {}).get("exit_policy") == "broker_expiry"


def legacy_unconfirmed(session: dict) -> bool:
    return session["status"] == "error" and session.get("reason") == (
        f"{session['session_date']}: SPY close unconfirmed at expiry; "
        "reconcile broker fills, exercise/assignment and SPY shares")


def _interrupted_entry_times(session: dict) -> dict[str, datetime]:
    """A balanced, durably priced SPY combo awaiting its per-leg trade records."""
    legs = session["legs"]
    fills = session["fills"]
    if (session["mode"] != "alpaca_paper" or len(legs) != 4
            or {l["role"] for l in legs} != {"short_call", "short_put", "long_call", "long_put"}
            or len({l.get("qty") for l in legs}) != 1 or not fills):
        return {}
    roles = {leg["role"] for leg in legs}
    if any(f.get("kind") != "entry" or not f.get("order_id") or f.get("role") not in roles for f in fills):
        return {}
    times = {}
    try:
        for leg in legs:
            qty = leg["qty"]
            executions = [f for f in fills if f["role"] == leg["role"]]
            if (leg.get("trade_id") or leg.get("exit_qty") or qty <= 0
                    or sum(f["qty"] for f in executions) != qty
                    or any(f["symbol"] != leg["symbol"] or f["side"] != leg["action"]
                           or f["qty"] <= 0 or f["price"] < 0 for f in executions)
                    or not isclose(sum(f["qty"] * f["price"] for f in executions) / qty,
                                   leg["entry_price"], abs_tol=0.0001)):
                return {}
            times[leg["role"]] = min(datetime.fromisoformat(f["ts"]) for f in executions)
    except (TypeError, KeyError, ValueError):
        return {}
    return times


_last_issue: dict[str, str] = {}


MAX_EXIT_REJECTIONS = 3


async def dispose_delivered_shares() -> dict:
    """Sell (or buy back) SPY shares delivered by exercise/assignment with a MARKET
    order as soon as the broker shows them. Only when the read-only reconciliation has
    proved the lot is the fly's alone, and no exit for it is already working (so a
    restart or a 5-minute re-check never sends a second order). Holds the shared
    ``spy_share_lock`` so it can't interleave with the kill switch's flatten. After
    ``MAX_EXIT_REJECTIONS`` definite rejections for the lot it stops and asks a human.
    Returns what it did."""
    from app.broker.orders import spy_share_lock

    async with spy_share_lock():
        return await _dispose_locked()


async def _dispose_locked() -> dict:
    from app.broker.ledger import reconcile_spy_share_close
    from app.broker.orders import submit_delivered_spy_exit
    from app.services.alerts import send_alert

    delivery = await reconcile_spy_share_close()
    if delivery.issue:
        if _last_issue.get("issue") != delivery.issue:     # alert once per new issue
            _last_issue["issue"] = delivery.issue
            await send_alert("spy_delivery", f"Delivered SPY shares not sold: {delivery.issue}")
        return {"action": "held", "detail": delivery.issue}
    _last_issue.pop("issue", None)
    if not delivery.owned:
        return {"action": "none"}
    if delivery.working:
        return {"action": "working"}
    lots = await store.open_spy_deliveries()
    if len(lots) != 1:
        return {"action": "held", "detail": "expected exactly one delivered SPY lot"}
    lot = lots[0]
    shares = lot["remaining"] if lot["qty"] > 0 else -lot["remaining"]
    rejected = sum(1 for _, _, state in lot["refs"].values() if state == "rejected")
    if rejected >= MAX_EXIT_REJECTIONS:
        detail = (f"{rejected} market exits for {abs(shares)} delivered SPY shares were "
                  "rejected; not retrying, close them by hand")
        if _last_issue.get("refusal") != detail:
            _last_issue["refusal"] = detail
            await send_alert("spy_delivery", f"Delivered SPY shares not sold: {detail}",
                             {"shares": shares})
        return {"action": "held", "detail": detail}
    out = await submit_delivered_spy_exit(shares, reason=f"lot {lot['id']}")
    msg = (f"Delivered SPY shares: market {'sell' if shares > 0 else 'buy'} x{abs(shares)} "
           + ("sent" if out.get("transmitted") else f"NOT sent ({out.get('detail')})"))
    logger.warning(msg)
    if out.get("transmitted"):
        _last_issue.pop("refusal", None)
        await send_alert("spy_delivery", msg, {"order_id": out.get("order_id"), "shares": shares})
    elif _last_issue.get("refusal") != out.get("detail"):   # alert once per new refusal
        _last_issue["refusal"] = out.get("detail")
        await send_alert("spy_delivery", msg, {"shares": shares})
    return {"action": "submitted" if out.get("transmitted") else "refused",
            "detail": out.get("detail"), "order_id": out.get("order_id")}


async def reconcile_delivered_shares(session: dict) -> dict:
    """Close the delivered stock exposure at market (``dispose_delivered_shares``), then
    book the session once a confirmed, attributed trade has closed it."""
    from app.broker.ledger import reconcile_spy_share_close

    try:
        await dispose_delivered_shares()
    except Exception:  # never block the booking check; the next pass retries
        logger.exception("Selling delivered SPY shares failed")
    await reconcile_spy_share_close()
    session = await store.get_session(session["strategy_key"], session["session_date"])
    if session["status"] != "shares_open":
        return session
    evidence = (session.get("reconciliation") or {}).get("expiry") or {}
    shares = evidence.get("shares")
    stock = await store.delivered_share_exit(session["strategy_key"], evidence.get("stock_trade_id"))
    if not (stock and shares and stock["side"] == ("buy" if shares > 0 else "sell")
            and stock["quantity"] == abs(shares)):
        return session
    result = deepcopy(session)
    result["reconciliation"]["expiry"]["stock_exit"] = {
        "order_id": stock["order_id"], "quantity": stock["quantity"],
        "price": stock["price"], "time": stock["time"].isoformat(),
    }
    pnl = option_premium_cash(session["fills"]) + evidence["cash"] + shares * stock["price"] - session["fees"]
    result.update(status="settled", closed_time=stock["time"], realized_pnl=round(pnl, 2),
                  reason="Broker confirmed expiration and the closing fill for delivered shares")
    return await store.record_expiry(result, "shares_open", [])


async def reconcile_session_expiry(session: dict) -> dict:
    from app.strategies.xsp_iron_fly.expiry_evidence import reconcile_spy_expiry

    before = session["status"]
    recovering_entry = (before == "entering" and uses_broker_expiry(session)
                        or before == "expiry_pending" and (session.get("reconciliation") or {}).get("interrupted_entry"))
    if before not in ("open", "expiry_pending") and not legacy_unconfirmed(session) and not recovering_entry:
        return session
    recovered = _interrupted_entry_times(session) if recovering_entry else {}
    remaining = {leg["role"]: leg for leg in session["legs"]
                 if (recovering_entry or leg.get("status") in ("open", "stopping"))
                 and (leg.get("qty") or 0) > (leg.get("exit_qty") or 0)}
    if not remaining and not recovering_entry:
        return session
    if recovering_entry and not recovered:
        evidence = {"status": "ambiguous", "issues": ["Interrupted entry lacks a complete, priced combo fill"]}
    else:
        try:
            evidence = await reconcile_spy_expiry(session)
        except Exception:  # Broker unavailable. A later poll or restart retries the same session.
            logger.exception("Unable to read SPY expiry evidence for %s", session["session_date"])
            evidence = {"status": "pending", "issues": ["Broker expiration records unavailable"]}

    if evidence["status"] == "confirmed":
        by_role = evidence["legs"]
        states = await store.trade_states([leg["trade_id"] for leg in remaining.values()
                                           if leg.get("trade_id")])
        if remaining.keys() != by_role.keys() or any(
            by_role[role]["quantity"] != leg["qty"] - (leg.get("exit_qty") or 0)
            for role, leg in remaining.items()
        ):
            evidence = {"status": "ambiguous", "issues": ["Broker quantities differ from remaining legs"]}
        elif not recovered and any(states.get(leg.get("trade_id"), {}).get("status") != "open"
                                   for leg in remaining.values()):
            evidence = {"status": "ambiguous", "issues": ["An option trade is missing or already closed"]}
        elif recovered and await store.has_recorded_legs(
                session["strategy_key"], [leg["occ"].replace(" ", "") for leg in remaining.values()]):
            evidence = {"status": "ambiguous", "issues": ["An interrupted entry has unlinked option trade records"]}
        elif any(leg.get("exit_reason") == "kill_switch" for leg in session["legs"]):
            evidence = {"status": "ambiguous", "issues": ["An earlier option exit is unpriced"]}

    result = deepcopy(session)
    rec = dict(result.get("reconciliation") or {})
    if recovering_entry:
        rec["interrupted_entry"] = True
    rec["expiry"] = evidence
    result["reconciliation"] = rec
    if evidence["status"] != "confirmed":
        result.update(status="expiry_pending", realized_pnl=None,
                      reason="; ".join(evidence.get("issues") or ["Awaiting broker expiration records"]))
        if result == session:
            return session
        return await store.record_expiry(result, before, [])

    closes = []
    for leg in result["legs"]:
        outcome = evidence["legs"].get(leg["role"])
        if outcome is None:
            continue
        delivered = any(event["type"] != "OPEXP" for event in outcome["events"])
        price = pnl = None
        if not delivered:
            # The remaining contracts expired worthless. Keep prior traded exits at their prices.
            price = (leg.get("exit_price") or 0) * (leg.get("exit_qty") or 0) / leg["qty"]
            fills = [f for f in result["fills"] if f["role"] == leg["role"]]
            cash = sum(f["qty"] * f["price"] * 100 * (1 if f["side"] == "SELL" else -1)
                       - f["fee"] for f in fills)
            pnl = round(cash, 2)
        leg.update(status="delivered" if delivered else "expired",
                   exit_reason="broker_delivery" if delivered else "broker_expiration",
                   expiry_quantity=outcome["quantity"], exit_time=session["close_time"].isoformat(),
                   pnl=pnl)
        closes.append((leg, price, pnl))

    if recovered:
        result["entry_time"] = min(recovered.values())
        result["contracts"] = result["legs"][0]["qty"]
        result["net_credit"] = round(sum(l["entry_price"] * (1 if l["action"] == "SELL" else -1)
                                         for l in result["legs"]), 4)

    shares = evidence["shares"]
    stock_basis = None
    if shares:
        # Opposite deliveries at different strikes need a stock-lot matching policy.
        quantities = [event["shares"] for leg in evidence["legs"].values()
                      for event in leg["events"] if event.get("shares")]
        if quantities and all(q * shares > 0 for q in quantities):
            stock_basis = round(-evidence["cash"] / shares, 6)
        result.update(status="shares_open", closed_time=None, realized_pnl=None,
                      reason=f"Broker confirmed delivery of {shares:+d} SPY shares")
        recorded = await store.record_expiry(result, before, closes, stock_basis, recovered)
        if recorded.get("status") == "shares_open":
            return await reconcile_delivered_shares(recorded)       # sell at market now
        return recorded
    else:
        realized = round(option_premium_cash(result["fills"]) + evidence["cash"] - result["fees"], 2)
        result.update(status="settled", closed_time=result["close_time"], realized_pnl=realized,
                      reason="Broker confirmed expiration and delivery on all remaining legs")
    return await store.record_expiry(result, before, closes, stock_basis, recovered)


async def reconcile_pending_spy_expiries() -> None:
    """Startup pass. Reads broker records and books evidence. The only order it can send
    is the market exit for SPY shares delivered to the fly (``dispose_delivered_shares``)."""
    now = datetime.now(ET)
    sessions = await store.unfinished_before("spy_iron_fly", now.date() + timedelta(days=1))
    for session in sessions:
        if not (session.get("close_time") and session["close_time"] <= now):
            continue
        if session["status"] == "shares_open":
            await reconcile_delivered_shares(session)
        elif (uses_broker_expiry(session) or session["status"] == "expiry_pending"
                or legacy_unconfirmed(session)):
            await reconcile_session_expiry(session)


async def monitor_stopped_spy_expiries() -> None:
    """Keep reading delayed activities after an operator stops the worker or restarts the app."""
    from app.engine.manager import engine_manager
    while True:
        # Startup recovery performs the initial pass. A running worker handles its own sessions.
        await asyncio.sleep(300)
        if not engine_manager.is_running("spy_iron_fly"):
            try:
                await reconcile_pending_spy_expiries()
            except Exception:
                logger.exception("Stopped SPY strategy settlement check failed")
