"""Book an in-app QQQ spread held to expiry, only from Alpaca paper broker evidence.

A spread still open after the close is left at ``status="error"`` by the runner and
its two leg TradeRecords stay open. QQQ options settle physically, so the app ledger
keeps the expired legs "held" until confirmed broker activities (OPEXP / OPASN /
OPEXC / OPXRC and the linked QQQ stock trades) retire them. This module reads those
activities with the evidence code the SPY fly uses (``iron_fly.expiry_evidence``),
then commits the outcome:

* confirmed, no net shares: legs closed at their settlement value, session ``settled``;
* confirmed with net shares (a pin): legs closed, an open QQQ share record, session
  ``shares_open`` and an alert to close the shares by hand (they are never sold here);
* pending: nothing changes (Alpaca paper can post the next morning);
* ambiguous: nothing changes, one alert per session per issue.

Only GET requests reach the broker. It runs at startup recovery and every five
minutes whether or not the QQQ worker runs (the runner never books expiry itself).
"""
from __future__ import annotations

import asyncio
import logging
import time
from copy import deepcopy
from datetime import date, datetime, timezone
from urllib.parse import quote

from app.broker import alpaca_client as ac
from app.strategies.iron_fly.expiry_evidence import Ambiguous, reconcile_expiry
from app.qqq_keys import QQQ_RECORD_KEYS
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread import store
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.sweeps import sweep_price

logger = logging.getLogger("trading.qqq_spread.expiry")

KEY = QQQ_RECORD_KEYS[0]            # main; every day is booked under its own row's key
UNDERLYING = "QQQ"
AFTER_CLOSE_REASON = "position still open after the close"     # runner._after_close
STALE_REASON_PREFIX = "legs still held after expiry day"          # runner._resolve_stale
HOLDING = ("entering", "open", "closing")
# ADR-0012: the same per-fill estimate as the runner (params.fees_per_contract), so
# runner- and expiry-booked sessions agree. Only a leg Alpaca liquidated in this path
# is a new fill; a worthless expiry or an exercise/assignment books no estimate - the
# next-day true-up (strategy_fee_actuals) carries whatever Alpaca actually charged.
FEE_PER_CONTRACT = QqqSpreadParams.fees_per_contract
INTERVAL = 300.0
# The ledger counts delivered shares from the evidence: the kill switch's tagged sale (booked
# by book_kill_share_sales) or Alpaca's own liquidation (ADR-0022 section 8) nets them out.
# What the user is told to do about them: store.shares_advice.

_alerted: set[tuple[int, str]] = set()


def _close(day: date) -> datetime | None:
    plan = L.session_plan(day)
    return plan.close if plan else None


def eligible(sess: dict, now: datetime) -> bool:
    """A past session the runner will not write again that may still hold expired legs.

    Today's holding rows stay with the runner until its after-close step marks them
    ``error``: it saves the whole row from memory and would overwrite the evidence."""
    close = _close(sess["session_date"])
    if close is None or now < close:
        return False
    if sess["status"] == "expiry_pending":
        return True                      # runner._after_close: knowingly held to expiry
    if sess["status"] == "error":
        reason = sess.get("reason") or ""
        return reason == AFTER_CLOSE_REASON or reason.startswith(STALE_REASON_PREFIX)
    return sess["status"] in HOLDING and sess["session_date"] < now.astimezone(L.ET).date()


def _now() -> datetime:
    return datetime.now(timezone.utc)


AWAITING = "awaiting broker expiry booking"
AWAITING_STATUSES = ("expiry_pending", "error")       # "error" only with AFTER_CLOSE_REASON
AWAITING_UNTIL = (9, 30)                              # ET, on the next session day


def _awaiting_deadline(day: date) -> datetime | None:
    nxt = L.next_session_day(day)
    return (datetime.combine(nxt, datetime.min.time(), L.ET).replace(
        hour=AWAITING_UNTIL[0], minute=AWAITING_UNTIL[1]) if nxt else None)


async def _all(read, *args) -> list[dict]:
    """``read(key, ...)`` for every QQQ spread whose saved days count, oldest day first."""
    rows = [r for key in QQQ_RECORD_KEYS for r in await read(key, *args)]
    return sorted(rows, key=lambda r: r["session_date"])


def _who(sess: dict) -> str:
    """The spread's name in alerts and Journal lines; main's stays "QQQ spread"."""
    return "QQQ spread" if sess["strategy_key"] == KEY else "QQQ edge spread"


def _spread(sess: dict) -> str:
    return "spread" if sess["strategy_key"] == KEY else _who(sess)


async def awaiting_booking(now: datetime | None = None) -> dict[str, int]:
    """Legs a QQQ session held through its expiry whose broker outcome isn't booked yet:
    {unpadded OCC symbol: the app's signed quantity}. Alpaca paper removes exercised,
    assigned or expired contracts from the account hours before it posts the
    OPASN/OPEXC/OPEXP activities this reconciler books from, so an account that is
    FLAT in exactly this quantity is the expected gap, not a mismatch (callers check
    flatness and the exact quantity; this only names the symbols). Only sessions
    awaiting expiry evidence (expiry_pending, error with the after-close reason, or a row
    still holding past its close), from their expiry close until 09:30 ET on the next session day: after that a gap is
    a real mismatch again. The ledger still holds the legs; nothing is retired here."""
    now = now or _now()
    out: dict[str, int] = {}
    for sess in await _all(store.expiry_candidates, now.astimezone(L.ET).date()):
        # A row still "open"/"closing"/"entering" past its close is held to expiry too
        # (ADR-0022): a kill between 16:00 and the runner's 16:04 pass stops the worker
        # before it moves the row to expiry_pending.
        if sess["status"] not in AWAITING_STATUSES + HOLDING or (
                sess["status"] == "error" and sess.get("reason") != AFTER_CLOSE_REASON):
            continue
        close, until = _close(sess["session_date"]), _awaiting_deadline(sess["session_date"])
        if close is None or until is None or not close <= now < until:
            continue
        for tr in (await store.leg_records(sess["data"].get("trade_ids") or {})).values():
            if tr["status"] != "open" or tr["strategy_key"] != sess["strategy_key"]:
                continue
            sym = ac.occ_unpadded(tr["symbol"])
            qty = int(tr["quantity"] or 0) * (1 if tr["side"] == "buy" else -1)
            out[sym] = out.get(sym, 0) + qty
    return {sym: qty for sym, qty in out.items() if qty}


async def awaiting_or_empty(now: datetime | None = None) -> dict[str, int]:
    """``awaiting_booking`` for shared callers (recovery, the kill switch): {} on any
    error, so an unreadable store keeps today's fail-closed behaviour."""
    try:
        return await awaiting_booking(now)
    except Exception:  # noqa: BLE001
        logger.exception("QQQ awaiting-expiry lookup failed; treating none as awaiting")
        return {}


async def _open_legs(sess: dict) -> tuple[list[dict], dict]:
    """The session's open legs, from their TradeRecords."""
    data = sess["data"]
    sig = data.get("signal") or {}
    ids = data.get("trade_ids") or {}
    records = await store.leg_records(ids)
    if not sig or set(ids) != {"sell", "buy"} or set(records) != {"sell", "buy"}:
        raise Ambiguous("The session lacks its signal or leg trade records")
    legs = []
    for side, role, action in (("sell", "short", "SELL"), ("buy", "long", "BUY")):
        tr, symbol = records[side], sig[f"{role}_symbol"]
        if tr["strategy_key"] != sess["strategy_key"] or tr["symbol"] != symbol or tr["side"] != side:
            raise Ambiguous(f"The {role} leg trade record differs from the session signal")
        if tr["status"] != "open":
            continue
        qty = float(tr["quantity"] or 0)
        if qty <= 0 or qty != int(qty):
            raise Ambiguous(f"Invalid open quantity on the {role} leg trade record")
        legs.append({"role": role, "symbol": symbol, "occ": symbol, "right": sig["right"],
                     "strike": sig[f"{role}_strike"], "qty": int(qty), "exit_qty": 0,
                     "action": action, "trade": tr})
    if not legs:
        raise Ambiguous("No open leg trade records to reconcile")
    return legs, records


def _unpriced(records: dict) -> str | None:
    """"short" / "long": a leg closed with no exit price on record (the kill switch's own
    close). The day's P&L is then unknown: the open leg alone would show half a spread as
    the result. (Not ``pnl``: a leg partly closed and booked earlier already has one.)"""
    for side, tr in records.items():
        if tr["status"] != "open" and tr["exit_price"] is None:
            return "short" if side == "sell" else "long"
    return None


async def _liquidated_legs(sess: dict, legs: list[dict]) -> tuple[dict[str, dict], dict]:
    """Open legs that Alpaca's own expiration risk close (origin "broker",
    broker_reason "options_expiration") took out entirely, by role:
    ``{"qty", "price", "filled_at", "order_ids"}``. Alpaca can close only the short and
    let a far-OTM long expire; the runner books a liquidation only when both legs were
    closed, so such a leg is still open here. Its exit price is Alpaca's fill. What the
    runner already booked (``data.broker_liquidation.qty``, taken off both leg records)
    is not counted again. A leg Alpaca closed only in part is ambiguous. Also returns
    the raw broker fills by symbol, for the evidence reader."""
    from app.broker.ledger import broker_expiration_fills
    try:
        fills = await broker_expiration_fills({leg["symbol"] for leg in legs})
    except ValueError as exc:
        raise Ambiguous(f"Alpaca expiration close without a usable price: {exc}") from exc
    booked = sess["data"].get("broker_liquidation") or {}
    prior = int(booked.get("qty") or 0)
    out = {}
    for leg in legs:
        f = fills.get(ac.occ_unpadded(leg["symbol"]))
        if not f:
            continue
        # Alpaca buys back a short (+) and sells a long (-); anything else isn't a close.
        closed = f["qty"] if leg["action"] == "SELL" else -f["qty"]
        unbooked = min(max(0, closed - prior), leg["qty"])
        if unbooked == 0:
            continue
        if unbooked < leg["qty"]:
            raise Ambiguous(f"Alpaca's expiration close took {unbooked} of {leg['qty']} "
                            f"{leg['role']} contracts; book the rest by hand")
        # After a sweep the runner booked, Alpaca's average also covers that sweep:
        # this remainder is priced at its own sweep's fill, not the running average.
        out[leg["role"]] = {"qty": leg["qty"], "price": sweep_price(f, booked, leg["role"]),
                            "filled_at": f["filled_at"], "order_ids": f["order_ids"]}
    return out, fills


async def _evidence_session(sess: dict, close: datetime, legs: list[dict],
                            broker_fills: dict | None = None) -> dict:
    """The session in the shape the shared evidence reader takes: these open legs and
    the fills of the session's own recorded orders on them, plus Alpaca's expiration
    risk-close fills on them (already booked by the runner), marked ``broker``."""
    data = sess["data"]
    # ``entry_order`` is saved only when the entry ends. A day whose app stopped before that
    # has its entry orders in ``entry_late_fills`` (every fill recovery read), nowhere else.
    order_ids = list(dict.fromkeys(
        [*((data.get("entry_order") or {}).get("order_ids") or []),
         *(str(f["id"]) for f in data.get("entry_late_fills") or []),
         *(oid for c in data.get("closes") or [] for oid in c.get("order_ids") or [])]))
    if not order_ids:
        raise Ambiguous("The session has no recorded order ids")
    # Weaker than SPY's fill cross-check: the SPY runner durably records each fill, but a
    # QQQ session records only order ids, so the "recorded" fills are rebuilt here from
    # the same broker orders the evidence reader re-reads. What still holds: every order
    # must carry the tsys-qqq_credit_spread- owner tag; FILL activities on the legs must
    # match these orders' fills exactly (complete, no excess); any external or
    # broker-initiated fill on a leg is ambiguous; and the orders' net fills must equal
    # the open leg-record quantities.
    orders = await asyncio.gather(*(ac.request("GET", f"/v2/orders/{quote(i, safe='')}",
                                               params={"nested": "true"}) for i in order_ids))
    symbols = {leg["symbol"] for leg in legs}
    fills = []
    for oid, order in zip(order_ids, orders):
        if not isinstance(order, dict) or order.get("id") != oid:
            raise Ambiguous(f"Cannot read recorded order {oid}")
        for part in order.get("legs") or [order]:
            symbol = ac.occ_unpadded(part.get("symbol") or "")
            qty = float(part.get("filled_qty") or 0)
            if symbol in symbols and qty:
                if qty != int(qty):
                    raise Ambiguous(f"Fractional fill on {symbol}")
                fills.append({"symbol": symbol, "order_id": oid,
                              "side": str(part.get("side") or ""), "qty": int(qty)})
    for symbol in symbols:
        for leg in ((broker_fills or {}).get(ac.occ_unpadded(symbol)) or {}).get("legs") or []:
            if leg["qty"]:
                fills.append({"symbol": symbol, "order_id": leg["id"], "broker": True,
                              "parent_id": leg.get("order_id"),
                              "side": "buy" if leg["qty"] > 0 else "sell",
                              "qty": abs(int(leg["qty"]))})
    evidence_session = {"ticker": UNDERLYING, "mode": "alpaca_paper", "status": "open",
                        "session_date": sess["session_date"].isoformat(),
                        "close_time": close.isoformat(),
                        "legs": [{k: v for k, v in leg.items() if k != "trade"} for leg in legs],
                        "fills": fills}
    return evidence_session


def _settlement(legs: list[dict], evidence: dict) -> tuple[dict[str, float], dict | None]:
    """Per-contract exit price of each leg, and the delivered-share lot if any.

    An OPEXP leg is worth 0. Paired deliveries that net to zero shares fix only the
    spread's value (the net delivery cash per contract, at most the width): it is
    carried on the short leg and the long leg is valued at 0, so the leg P&Ls sum to
    the session P&L. With net shares (a pin) every leg is valued at 0 and the shares
    are a lot at the delivery price (-cash / shares): option P&L plus that lot's
    eventual close is the full economic result."""
    shares, cash = int(evidence["shares"]), float(evidence["cash"])
    delivered = {leg["role"]: any(e["type"] != "OPEXP" for e in evidence["legs"][leg["role"]]["events"])
                 for leg in legs}
    prices = {leg["role"]: 0.0 for leg in legs}
    if shares:
        basis = -cash / shares
        if basis <= 0:
            raise Ambiguous("Delivered share cash implies a non-positive price")
        return prices, {"side": "buy" if shares > 0 else "sell", "quantity": abs(shares),
                        "price": round(basis, 4)}
    if any(delivered.values()):
        short = next((leg for leg in legs if leg["role"] == "short"), None)
        if short is None or not all(delivered.values()):
            raise Ambiguous("Offsetting deliveries do not pair the short and long legs")
        value = -cash / (100 * short["qty"])
        width = abs(float(legs[0]["strike"]) - float(legs[-1]["strike"]))
        if value < 0 or value > width + 1e-9:
            raise Ambiguous("Net delivery cash lies outside the spread's width")
        prices["short"] = round(value, 4)
    return prices, None


def _no_price(leg: str) -> str:
    return (f"the {leg} leg was closed with no exit price on record (the kill switch). The app "
            f"books it from Alpaca's fills as soon as they can be read; check Alpaca for an "
            f"assignment or delivery")


async def _alert_once(sess: dict, issue: str, key: str | None = None) -> None:
    """One alert per session and issue, ever: remembered in memory and on the session
    row (``data.expiry_alerts``), so a restart doesn't repeat it. ``key`` names the
    issue when its text carries numbers that move (an account position, a count): the
    alert is then once per session and key, not once per wording."""
    key = key or issue
    if (sess["id"], key) in _alerted:
        return
    _alerted.add((sess["id"], key))
    try:
        if not await store.note_expiry_alert(sess["id"], key):
            return
    except Exception:  # noqa: BLE001 - alert anyway rather than stay silent
        logger.exception("QQQ expiry alert could not be recorded")
    msg = f"{_who(sess)} {sess['session_date']} expiry needs reconciliation: {issue}"
    logger.warning(msg)
    try:
        from app.services.alerts import send_alert
        await send_alert("qqq_spread", msg, {"session_date": str(sess["session_date"])})
    except Exception:  # noqa: BLE001 - an alert channel must not break reconciliation
        logger.exception("QQQ expiry alert failed")


async def _journal(sess: dict, msg: str, level: str = "info") -> None:
    try:
        from app.services.journal import log_event
        await log_event(msg, level=level, category="trade",
                        strategy_key=sess["strategy_key"])
    except Exception:  # noqa: BLE001
        logger.exception("journal write failed")


async def reconcile_qqq_expiry(session: dict, *, now: datetime | None = None) -> dict:
    """Read broker evidence for one session and book it if confirmed. Returns the row."""
    now = now or datetime.now(timezone.utc)
    sess = await store.get_session(session["strategy_key"], session["session_date"])
    if sess is None or not eligible(sess, now):
        return sess or session
    close = _close(sess["session_date"])
    liquidated: dict[str, dict] = {}
    records: dict[str, dict] = {}
    try:
        all_legs, records = await _open_legs(sess)
        liquidated, broker_fills = await _liquidated_legs(sess, all_legs)
        # From the orders just read: a spread the user closed at Alpaca never expires.
        from app.strategies.qqq_credit_spread import hand_closes
        if await hand_closes.check_day(sess["strategy_key"], sess["session_date"], now=now,
                                       refresh=False, final=True) != "none":
            return await store.get_session(sess["strategy_key"], sess["session_date"]) or sess
        legs = [leg for leg in all_legs if leg["role"] not in liquidated]
        if legs:
            evidence_session = await _evidence_session(sess, close, legs, broker_fills)
            evidence = await reconcile_expiry(evidence_session, underlying=UNDERLYING,
                                              owner=sess["strategy_key"], now=now)
        else:   # Alpaca closed every open leg itself: nothing left to expire
            evidence = {"status": "confirmed", "issues": [], "legs": {}, "shares": 0,
                        "cash": 0.0}
    except (Ambiguous, KeyError, TypeError, ValueError) as exc:
        evidence = {"status": "ambiguous", "issues": [str(exc)]}
    except Exception as exc:  # broker unreadable: a later pass retries
        logger.warning("QQQ expiry evidence unavailable for %s: %r", sess["session_date"], exc)
        return sess
    if evidence["status"] == "pending":
        return sess
    try:
        if evidence["status"] != "confirmed":
            raise Ambiguous("; ".join(evidence.get("issues") or ["Unconfirmed broker evidence"]))
        by_role = evidence["legs"]
        if by_role.keys() != {leg["role"] for leg in legs} or any(
                by_role[leg["role"]]["quantity"] != leg["qty"] for leg in legs):
            raise Ambiguous("Broker quantities differ from the open leg records")
        prices, stock = _settlement(legs, evidence) if legs else ({}, None)
    except Ambiguous as exc:
        leg = _unpriced(records)
        await _alert_once(sess, f"{exc}; {_no_price(leg)}" if leg else str(exc), key=str(exc))
        return sess

    closes, gross, premium, fees, fill_fees = [], 0.0, 0.0, 0.0, 0.0
    proof_legs = {}
    liquidated_proof = {}
    originals = sess["data"].get("leg_quantity")

    def leg_fee(tr: dict, held: int, filled: bool) -> float:
        return store.row_fee(FEE_PER_CONTRACT, held, tr.get("pnl") is not None,
                             store._original(originals, tr["id"]), final_fill=filled)
    for leg in all_legs:
        liq = liquidated.get(leg["role"])
        if liq is None:
            continue
        tr = leg["trade"]
        sign = 1 if leg["action"] == "SELL" else -1
        entry = float(tr["entry_price"] or 0)
        pnl = round(sign * (entry - liq["price"]) * leg["qty"] * 100, 2)
        fee = leg_fee(tr, leg["qty"], filled=True)
        closes.append((tr["id"], liq["price"], pnl, fee))
        gross += pnl
        fees += fee
        fill_fees += round(FEE_PER_CONTRACT * leg["qty"], 2)     # a new fill (one leg)
        premium += sign * entry * leg["qty"] * 100
        # Kept apart from ``legs``: the ledger already retires these contracts from
        # Alpaca's own order, and expiry_adjustments must not retire them again.
        liquidated_proof[leg["role"]] = {**liq, "symbol": leg["symbol"],
                                         "action": leg["action"], "trade_id": tr["id"]}
    for leg in legs:
        role, tr = leg["role"], leg["trade"]
        sign = 1 if leg["action"] == "SELL" else -1
        entry = float(tr["entry_price"] or 0)
        pnl = round(sign * (entry - prices[role]) * leg["qty"] * 100, 2)
        fee = leg_fee(tr, leg["qty"], filled=False)
        closes.append((tr["id"], prices[role], pnl, fee))
        gross += pnl
        fees += fee
        premium += sign * entry * leg["qty"] * 100
        proof_legs[role] = {**by_role[role], "symbol": leg["symbol"], "action": leg["action"],
                            "settlement_price": prices[role], "trade_id": tr["id"]}
    shares = int(evidence["shares"])
    unpriced = _unpriced(records)
    result = deepcopy(sess)
    fees = round(fees, 2)
    if fill_fees:
        result_fees = round(float(sess["data"].get("fees") or 0.0) + fill_fees, 2)
    else:
        result_fees = sess["data"].get("fees")
    result["data"]["expiry"] = {**evidence, "legs": proof_legs, "fees": fees,
                                "liquidated": liquidated_proof,
                                "premium_cash": round(premium, 2),
                                "booked_at": now.astimezone(timezone.utc).isoformat()}
    if result_fees is not None:
        result["data"]["fees"] = result_fees
        result["data"]["fees_status"] = "estimated"
    day = sess["session_date"].isoformat()
    # A spread held to expiry carries a provisional max loss in realized_pnl (the
    # runner's _book_provisional): the actual outcome is added to the P&L booked before
    # it (``base``), never on top of the provisional figure.
    provisional = sess["data"].get("provisional_pnl")
    prior = provisional.get("base") if provisional else sess.get("realized_pnl")
    # a day Alpaca partly liquidated at 15:45 says so: "Alpaca liquidated 61 of 64 at
    # 0.80; 3 held to expiry - Broker confirmed ..."
    note = store.liquidation_note(sess["data"])
    note = f"{note}held to expiry - " if note else ""
    if shares:
        result.update(status="shares_open", realized_pnl=None,
                      reason=f"{note}Broker confirmed delivery of {shares:+d} QQQ shares. "
                             f"{store.shares_advice(shares)}")
        if provisional:
            result["data"]["provisional_pnl"] = {**provisional, "status": "superseded",
                                                 "actual": None, "booked_at": now.isoformat()}
    elif unpriced:
        # The contracts are gone (retired from the ledger, record closed), the P&L is not
        # known. What is known stays on the row for booking by hand.
        result["data"]["pnl_unknown"] = {"leg": unpriced,
                                         "known": round((prior or 0.0) + gross - fees, 2)}
        if provisional:
            result["data"]["provisional_pnl"] = {**provisional, "status": "superseded",
                                                 "actual": None, "booked_at": now.isoformat()}
        result.update(status="settled", realized_pnl=None,
                      reason=f"{note}Broker confirmed expiration; P&L unknown: {_no_price(unpriced)}")
    else:
        realized = round((prior or 0.0) + gross - fees, 2)
        delivered = any(e["type"] != "OPEXP" for leg in proof_legs.values() for e in leg["events"])
        liq = "".join(f"; {role} closed by Alpaca's expiration liquidation @ {v['price']:.2f}"
                      for role, v in liquidated_proof.items())
        result.update(status="settled", realized_pnl=realized,
                      reason=(note + ("Broker confirmed expiration" if proof_legs else
                               "Closed by Alpaca's expiration liquidation") +
                              (" with offsetting share deliveries" if delivered else "") +
                              (liq if proof_legs else "") +
                              f"; P&L ${realized:+,.2f}"))
        if provisional:
            change = round(realized - float(provisional["pnl"]), 2)
            result["data"]["provisional_pnl"] = {
                **provisional, "status": "confirmed" if change == 0 else "adjusted",
                "actual": realized, "adjustment": change, "booked_at": now.isoformat()}
            result["reason"] += (" (matches the provisional figure)" if change == 0 else
                                 f" (provisional ${float(provisional['pnl']):+,.2f} adjusted "
                                 f"by ${change:+,.2f})")
    try:
        row, booked = await store.record_expiry(result, sess["status"], closes, close, stock)
    except ValueError as exc:
        await _alert_once(sess, str(exc))
        return sess
    if booked:
        await _journal(sess, f"{_who(sess)} {day}: {result['reason']}")
        if unpriced:
            await _alert_once(sess, f"P&L unknown: {_no_price(unpriced)}", key="kill-no-price")
        if shares:
            msg = (f"Delivered {shares:+d} QQQ shares from the {day} {_spread(sess)}. "
                   f"{await share_advice()} {XSP_BUYING_POWER_NOTE}")
            await _journal(sess, msg, level="error")
            try:
                from app.services.alerts import send_alert
                await send_alert("qqq_spread", msg, {"shares": shares, "session_date": day})
            except Exception:  # noqa: BLE001
                logger.exception("QQQ delivered-share alert failed")
    return row


# --- the kill switch's sale of delivered shares (ADR-0022 sections 8 and 10) ----------
_FINAL_ORDER = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _order_time(o: dict) -> str | None:
    """When the order traded: its fill time, else its last update (a partly filled order
    canceled later has no filled_at), else its submission."""
    return o.get("filled_at") or o.get("updated_at") or o.get("submitted_at") or o.get("created_at")


def _kill_share_orders(orders: list[dict], reduce: str, after: datetime) -> list[dict]:
    """The app's tagged single-leg QQQ stock orders submitted after ``after`` on the
    reducing side, oldest first. The app trades shares only from the kill switch."""
    out = []
    for o in orders:
        if o.get("symbol") != "QQQ" or o.get("order_class") == "mleg" or o.get("side") != reduce:
            continue
        at = _ts(o.get("submitted_at") or o.get("created_at"))
        if at is not None and at > after:
            out.append((at, o))
    return [o for _, o in sorted(out, key=lambda x: x[0])]


def _allocate(pool: list[dict], left: dict[str, int], start: datetime | None,
              need: int) -> list[tuple[dict, int]]:
    """Oldest first: the quantity each order in ``pool`` submitted after ``start`` gives
    a lot that still needs ``need`` shares, from what ``left`` says each order has not
    given yet. Both matchers (the kill switch's and Alpaca's) allocate this one way."""
    out: list[tuple[dict, int]] = []
    if start is None:
        return out
    for o in pool:
        at = _ts(o.get("submitted_at") or o.get("created_at"))
        if at is None or at <= start:
            continue
        take = min(left[o["id"]], need - sum(t for _, t in out))
        if take > 0:
            out.append((o, take))
    return out


def _kill_start(sess: dict) -> datetime | None:
    """The kill switch's sale counts for a lot only after the lot was booked (its
    delivery), else after the expiry close."""
    booked = ((sess.get("data") or {}).get("expiry") or {}).get("booked_at")
    return _ts(booked) if booked else _close(sess["session_date"])


async def _share_close_state(source: str = "kill_switch") -> tuple[list[dict], dict, dict[str, int]]:
    """The shares_open sessions (oldest first), their open lots by session id, and the
    share quantity of each order already booked against an earlier lot."""
    from sqlalchemy import select
    from app.db.models import QqqSpreadSession, TradeRecord
    async with store.session_scope() as db:
        rows = (await db.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key.in_(QQQ_RECORD_KEYS),
            QqqSpreadSession.status.in_(("shares_open", "settled"))
        ).order_by(QqqSpreadSession.session_date, QqqSpreadSession.id))).scalars().all()
        used: dict[str, int] = {}
        sessions, lots = [], {}
        for r in rows:
            proof = (r.data or {}).get("expiry") or {}
            if r.status == "settled":
                for f in proof.get("stock_fills") or []:
                    if f.get("source") == source:
                        used[f["order_id"]] = used.get(f["order_id"], 0) + int(f["quantity"])
                continue
            lot = await db.get(TradeRecord, proof.get("stock_trade_id"))
            if lot is not None and lot.status == "open" and lot.symbol == "QQQ":
                sessions.append(store._to_dict(r))
                lots[r.id] = {"side": lot.side, "quantity": int(lot.quantity or 0)}
    return sessions, lots, used


async def book_kill_share_sales(now: datetime | None = None) -> None:
    """Book the kill switch's market sale (or buy-to-cover) of ``shares_open`` days'
    delivered lots from its tagged order fills (``store.book_share_close``, source
    "kill_switch"). The kill sends ONE netted order for all the app's QQQ shares, so its
    fills are allocated to the lots oldest first, each lot only from orders sent after its
    delivery was booked, never reusing a quantity booked earlier. A lot filled exactly
    books; while an order still works it waits; once every order is final, a lot short of
    its shares (partial, canceled, rejected) alerts once with the state and shares left,
    and leftover shares beyond all lots alert once. Long and short lots at the same time
    offset in the ledger, so the kill sends nothing for them: alert, book nothing.
    Read-only at the broker; any error alerts once for that session and moves on."""
    now = now or datetime.now(timezone.utc)
    from app.broker import ledger
    sessions, lots, used = await _share_close_state()
    if not sessions:
        return
    if len({lots[s["id"]]["side"] for s in sessions}) > 1:
        for sess in sessions:
            await _alert_once(sess, "long and short delivered QQQ lots offset each other, so "
                                    "the kill switch sends no order for them; close by hand")
        return
    reduce = "sell" if lots[sessions[0]["id"]]["side"] == "buy" else "buy"
    orders = await ledger.app_orders("all")
    broker_orders: list | None = None

    async def alpaca_selling(sess) -> bool:
        """A broker-origin reducing QQQ order after this lot's close, still working or
        with fills: Alpaca is liquidating it too. Unreadable counts as selling (the
        shortfall alert waits a pass; Alpaca's matcher alerts a lasting outage)."""
        nonlocal broker_orders
        close = _close(sess["session_date"])
        if close is None:
            return False
        try:
            if broker_orders is None:
                broker_orders = await ledger.broker_share_orders(
                    min(c for c in (_close(x["session_date"]) for x in sessions) if c))
        except Exception:  # noqa: BLE001
            return True
        return any(o.get("origin") == "broker" and o.get("side") == reduce
                   and (o.get("status") not in _FINAL_ORDER or float(o.get("filled_qty") or 0) > 0)
                   and (_ts(o.get("submitted_at") or o.get("created_at")) or close) > close
                   for o in _reducing_stock_orders(broker_orders, reduce, close))

    after = _kill_start
    starts = [a for a in (after(s) for s in sessions) if a is not None]
    if not starts:
        return
    pool = _kill_share_orders(orders, reduce, min(starts))
    left = {o["id"]: int(float(o.get("filled_qty") or 0)) - used.get(o["id"], 0) for o in pool}
    working = [o for o in pool if o.get("status") not in _FINAL_ORDER]
    states = ", ".join(sorted({o.get("status") or "unknown" for o in pool})) or "none"
    for sess in sessions:
        try:
            need, fills, start = lots[sess["id"]]["quantity"], [], after(sess)
            for o, take in _allocate(pool, left, start, need):
                price, when = o.get("filled_avg_price"), _order_time(o)
                if price in (None, "") or not when:
                    raise ValueError(f"kill order {o['id']} has fills but no price or time")
                fills.append({"order_id": o["id"], "activity_id": None, "quantity": take,
                              "price": float(price), "time": when, "origin": o.get("origin"),
                              "broker_reason": o.get("broker_reason")})
            got = sum(f["quantity"] for f in fills)
            for f in fills:          # given to this lot, booked or not: never offered again
                left[f["order_id"]] -= f["quantity"]
            if got == need:
                row, done = await store.book_share_close(sess["id"], fills, "kill_switch", now)
                if done:
                    await _journal(sess, f"{_who(sess)} {sess['session_date']}: {row['reason']}")
            elif not working and any(
                    start is not None and _ts(o.get("submitted_at") or o.get("created_at")) > start
                    for o in pool) and not await alpaca_selling(sess):
                # only a lot a kill order came after, and not while Alpaca is selling the
                # same lot: then Alpaca's matcher books the mixed close or alerts it
                verb = "sold" if reduce == "sell" else "bought back"
                await _alert_once(sess, f"kill switch order(s) {states}: {verb} {got} of {need} "
                                        f"delivered QQQ shares; {need - got} still open")
        except Exception as exc:  # noqa: BLE001 - one lot must not block the others
            logger.exception("QQQ kill share-sale booking failed for %s", sess["session_date"])
            await _alert_once(sess, f"kill switch share sale not booked: {exc}")
    extra = sum(v for v in left.values() if v > 0)
    settled = [(await store.get_session(s["strategy_key"], s["session_date"]))["status"] == "settled"
               for s in sessions] if extra and not working else []
    if extra and not working and all(settled):
        await _alert_once(sessions[-1], f"kill switch traded {extra} QQQ shares beyond the "
                                        f"delivered lots; not booked")


# --- Alpaca's forced liquidation of delivered shares (ADR-0022 §8, PR C) ---------------
# docs/qqq-share-liquidation-table.md, rows S1-S12. Books ONLY orders Alpaca itself
# placed (origin "broker"); a sale by hand is never booked (the user's decision).
LIQ_FEED_ALERT_AFTER = 1800           # s: an unreadable order/position feed alerts after
_liq_feed_fail_since: datetime | None = None
# The broker marker (origin "broker") is an assumption until a real forced stock
# liquidation is seen. Every untagged QQQ share order after a delivery is kept WHOLE
# (Alpaca's raw order JSON, as the order listing returns it) once: on the session row
# (data.expiry.untagged_share_orders), in a JSON-lines evidence file and in the log.
EVIDENCE_FILE = "qqq-forced-share-liquidation.jsonl"
_seen_share_orders: set[str] = set()


def _evidence_path():
    from pathlib import Path
    from app.config import get_settings
    return Path(get_settings().history_cache_dir) / EVIDENCE_FILE


async def _keep_share_order_evidence(sessions: list[dict], orders: list[dict]) -> None:
    import json
    for o in orders:
        oid = str(o.get("id"))
        if oid in _seen_share_orders:
            continue
        _seen_share_orders.add(oid)
        logger.warning("QQQ untagged share order after a delivery (marker evidence): %s",
                       json.dumps(o, default=str, sort_keys=True))
        try:
            path = _evidence_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as fh:
                fh.write(json.dumps({"seen_at": datetime.now(timezone.utc).isoformat(),
                                     "order": o}, default=str, sort_keys=True) + "\n")
        except Exception:  # noqa: BLE001 - evidence must never block the booking
            logger.exception("QQQ share-order evidence file not written")
        for sess in sessions:                     # on each open lot's row, once per order
            fresh = await store.get_session(sess["strategy_key"], sess["session_date"])
            if fresh is None or fresh["status"] != "shares_open":
                continue
            kept = fresh["data"].setdefault("expiry", {}).setdefault("untagged_share_orders", [])
            if not any(str(x.get("id")) == oid for x in kept):
                kept.append(deepcopy(o))
                await store.save(fresh)


def _final(o: dict) -> bool:
    return (o.get("status") or "") in _FINAL_ORDER


def _reducing_stock_orders(orders: list[dict], reduce: str, after: datetime) -> list[dict]:
    """Untagged single-leg QQQ stock orders on the reducing side submitted after
    ``after``, oldest first (``ledger.broker_share_orders`` returns untagged ones)."""
    out = []
    for o in orders:
        if (o.get("symbol") != "QQQ" or o.get("order_class") == "mleg"
                or (o.get("asset_class") or "us_equity") != "us_equity" or o.get("side") != reduce):
            continue
        at = _ts(o.get("submitted_at") or o.get("created_at"))
        if at is not None and at > after:
            out.append((at, o))
    return [o for _, o in sorted(out, key=lambda x: x[0])]


SETTLED_WATCH_DAYS = 7     # calendar days (at least 4 sessions) a closed lot stays watched


async def _recent_settled_lots(now: datetime) -> list[tuple[dict, str]]:
    """Delivered lots whose share close was booked in the last SETTLED_WATCH_DAYS days,
    with the lot's side: a broker or kill sale after them that no booking used is a
    double close (both sold the same shares), and must not go unseen."""
    from sqlalchemy import select
    from app.db.models import QqqSpreadSession, TradeRecord
    out = []
    async with store.session_scope() as db:
        rows = (await db.execute(select(QqqSpreadSession).where(
            QqqSpreadSession.strategy_key.in_(QQQ_RECORD_KEYS), QqqSpreadSession.status == "settled"
        ).order_by(QqqSpreadSession.session_date, QqqSpreadSession.id))).scalars().all()
        for r in rows:
            proof = (r.data or {}).get("expiry") or {}
            closed = _ts((proof.get("share_close") or {}).get("booked_at"))
            if closed is None or (now - closed).total_seconds() > SETTLED_WATCH_DAYS * 86400:
                continue
            lot = await db.get(TradeRecord, proof.get("stock_trade_id"))
            if lot is not None and lot.symbol == "QQQ":
                out.append((store._to_dict(r), lot.side))
    return out


async def _alert_ledger_refusal(exc: "store.ShareLiquidationLedgerError", fallback: dict | None) -> None:
    """S15: the ledger refuses a booked liquidation - alert its cause at once, on the day
    it names (any age), else on ``fallback``."""
    sess = (await store.get_session(exc.strategy_key or KEY, exc.session_date)) if exc.session_date else None
    sess = sess or fallback
    if sess is not None:
        await _alert_once(sess, f"the ledger refuses a booked QQQ share liquidation ({exc}); "
                                f"the app's positions can't be computed until it is fixed "
                                f"by hand", key="liq-ledger")


def _mixed_fills(kill_alloc: list[tuple[dict, int]], alpaca: list[dict]) -> list[dict] | None:
    """A lot closed partly by the kill's tagged sale and partly by Alpaca's marked
    liquidation, as one booking: the kill's allocated fills (source kill_switch, each at
    its order's price) plus Alpaca's (source alpaca_liquidation). None while a kill order
    still works or has no price or time (nothing is booked from it)."""
    out = [{**f, "source": "alpaca_liquidation"} for f in alpaca]
    for o, take in kill_alloc:
        price, when = o.get("filled_avg_price"), _order_time(o)
        if not _final(o) or price in (None, "") or not when:
            return None
        out.append({"order_id": o["id"], "activity_id": None, "quantity": take,
                    "price": float(price), "time": when, "origin": o.get("origin"),
                    "broker_reason": o.get("broker_reason"), "source": "kill_switch"})
    return out


async def book_alpaca_share_liquidations(now: datetime | None = None) -> None:
    """Book Alpaca's forced liquidation of ``shares_open`` days' delivered lots (S1):
    broker-origin orders on the reducing side after each lot's expiry close, summing
    exactly to the lots (oldest first), every order final, no kill-switch or hand sale
    on the lot, and the account's QQQ position then equal to the app ledger's
    expectation. Anything else books nothing and alerts once per lot and kind: a partial
    (S2) or excess (S3) sale, a hand sale (S4, never booked), an account mismatch (S5),
    a lot closed partly by the kill switch and partly by Alpaca that doesn't add up
    exactly (one that does is booked as one close, the user's 12-19 decision), a second
    sale after a lot was already closed (a double close); a working order waits (S8), a
    kill order still working on a mixed lot too (silently); an unreadable
    feed retries quietly and alerts after 30 minutes (S6); a ledger that refuses a booked
    liquidation alerts at once. Read-only at the broker."""
    global _liq_feed_fail_since
    now = now or datetime.now(timezone.utc)
    sessions, lots, used = await _share_close_state("alpaca_liquidation")
    recent = await _recent_settled_lots(now)
    if not sessions and not recent:
        _liq_feed_fail_since = None
        if used:                    # S15 can come from a liquidation booked any time ago
            from app.broker import ledger
            try:
                await ledger.app_net_positions()
            except store.ShareLiquidationLedgerError as exc:
                await _alert_ledger_refusal(exc, None)
            except Exception:  # noqa: BLE001 - an unreadable feed is not this check's to report
                logger.debug("QQQ ledger check skipped: feed unreadable", exc_info=True)
        return
    if len({lots[s["id"]]["side"] for s in sessions}) > 1:
        advice = await share_advice()
        for sess in sessions:                                                    # S11
            await _alert_once(sess, "long and short delivered QQQ lots offset each other, so the app can't "
                                    f"book how they were closed: book these days by hand. {advice}",
                              key="liq-offset")
        return
    side = lots[sessions[0]["id"]]["side"] if sessions else recent[-1][1]
    recent = [s for s, sd in recent if sd == side]
    reduce = "sell" if side == "buy" else "buy"
    starts = {s["id"]: _close(s["session_date"]) for s in sessions}
    watch = list(starts.values()) + [_close(s["session_date"]) for s in recent]
    kill_watch = [_kill_start(s) for s in sessions + recent]
    if any(v is None for v in watch + kill_watch):
        return
    anchor = (sessions or recent)[-1]
    from app.broker import ledger
    try:
        orders = await ledger.broker_share_orders(min(watch))
        tagged = await ledger.app_orders("all")
        positions = await ledger.account_positions()
        app_net = await ledger.app_net_positions()
    except store.ShareLiquidationLedgerError as exc:
        # the ledger refuses a booked liquidation (more than the lot, or an app order):
        # not a feed outage - the app's positions can't be computed until it's fixed
        _liq_feed_fail_since = None
        await _alert_ledger_refusal(exc, anchor)
        return
    except Exception as exc:  # noqa: BLE001 - S6: retry quietly, alert once if it lasts
        logger.warning("QQQ share-liquidation read failed: %r", exc)
        _liq_feed_fail_since = _liq_feed_fail_since or now
        if (now - _liq_feed_fail_since).total_seconds() >= LIQ_FEED_ALERT_AFTER:
            since = _liq_feed_fail_since.astimezone(L.ET).date().isoformat()
            await _alert_once(anchor, "Alpaca's orders or positions can't be read, so a "
                                      "liquidation of the delivered shares can't be "
                                      "booked; retrying", key=f"liq-feed:{since}")
        return
    _liq_feed_fail_since = None
    pool = _reducing_stock_orders(orders, reduce, min(watch))
    await _keep_share_order_evidence(sessions, pool)
    broker = [o for o in pool if o.get("origin") == "broker"]
    other = [o for o in pool if o.get("origin") != "broker"
             and int(float(o.get("filled_qty") or 0)) > 0]
    if any(not _final(o) for o in broker):
        return                                                                    # S8
    # the kill switch's tagged sale, allocated to the lots exactly as book_kill_share_sales
    # does: a lot it sold any of is never Alpaca's to book
    _, _, kill_used = await _share_close_state("kill_switch")
    kpool = _kill_share_orders(tagged, reduce, min(kill_watch))
    kleft = {o["id"]: int(float(o.get("filled_qty") or 0)) - kill_used.get(o["id"], 0)
             for o in kpool}
    killed: dict[int, int] = {}
    kill_alloc: dict[int, list[tuple[dict, int]]] = {}
    for sess in sessions:
        alloc = _allocate(kpool, kleft, _kill_start(sess), lots[sess["id"]]["quantity"])
        killed[sess["id"]] = sum(t for _, t in alloc)
        kill_alloc[sess["id"]] = alloc
        for o, t in alloc:          # as book_kill_share_sales: given once, booked or not
            kleft[o["id"]] -= t
    # hand sales (no broker marker) allocated the same way: a lot one reached is never
    # booked (S4), and its shares are off the account though not off the app's ledger
    hpool = other
    hleft = {o["id"]: int(float(o.get("filled_qty") or 0)) for o in hpool}
    left = {o["id"]: int(float(o.get("filled_qty") or 0)) - used.get(o["id"], 0) for o in broker}
    matched: list[tuple[dict, list[dict]]] = []
    partial = 0          # signed shares Alpaca already sold from lots it can't book (S5)
    for sess in sessions:
        lot, start, kill = lots[sess["id"]], starts[sess["id"]], killed[sess["id"]]
        sign = 1 if lot["side"] == "buy" else -1
        halloc = _allocate(hpool, hleft, start, lot["quantity"] - kill)
        for o, t in halloc:
            hleft[o["id"]] -= t
        hand = sum(t for _, t in halloc)
        need, fills, priced = lot["quantity"] - kill - hand, [], True
        for o, take in _allocate(broker, left, start, need):
            price, when = o.get("filled_avg_price"), _order_time(o)
            if price in (None, "") or not when:
                await _alert_once(sess, f"Alpaca liquidation order {o['id']} has fills but no "
                                        f"price or time; not booked", key=f"liq-noprice:{o['id']}")
                priced = False
                break
            fills.append({"order_id": o["id"], "activity_id": None, "quantity": take,
                          "price": float(price), "time": when, "origin": o.get("origin"),
                          "broker_reason": o.get("broker_reason")})
        if not priced:
            continue                 # its quantity stays unallocated: S3 below, no booking
        got = sum(f["quantity"] for f in fills)
        for f in fills:
            left[f["order_id"]] -= f["quantity"]
        mixed = _mixed_fills(kill_alloc[sess["id"]], fills) if kill and got and not hand else None
        # A kill share order for this lot still working - filled or not yet (an unfilled
        # one is allocated nothing): wait silently, never alert S2/S13 just before the mixed
        # booking. An exact Alpaca-only close of the whole lot still books.
        kstart = _kill_start(sess)
        kill_working = any(not _final(o) and kstart is not None
                           and (_ts(o.get("submitted_at") or o.get("created_at")) or kstart) > kstart
                           for o in kpool)
        # ... or a close the kill still has to send (pending until the open, or being sent:
        # kill_share_close), which places the kill's part only after this booking pass
        kill_working = kill_working or ((sess.get("data") or {}).get("kill_share_close")
                                        or {}).get("status") in ("pending", "sending")
        if kill_working and not hand and not (not kill and got == need and fills):
            partial += sign * got   # Alpaca's part is off the account already (S5, other lots)
            continue        # the kill's order still works: decide once it is final (waits)
        if kill and mixed is not None and kill + got == lot["quantity"]:
            # The user's 12-19 decision: the kill's tagged sale and Alpaca's marked
            # liquidation close the lot exactly together: book both parts, each at its own
            # price and source (the ledger subtracts only Alpaca's).
            matched.append((sess, mixed))
        elif hand:                                                                # S4
            # before the mixed alert: a hand sale is named whatever else sold the lot, and
            # its untagged shares count for the other lots' S5 (the kill's are netted)
            partial += sign * (got + hand)
            n = hand
            also = f", besides Alpaca's {got}" if got else ""
            also += f" and the kill switch's {kill}" if kill else ""
            await _alert_once(sess, f"{n} QQQ shares were sold outside the app (no Alpaca "
                                    f"liquidation marker){also}; not booked - book it by hand",
                              key="liq-hand")
        elif kill:
            partial += sign * got
            if got:
                await _alert_once(sess, f"the delivered QQQ shares were closed partly by the kill "
                                        f"switch ({kill}) and partly by Alpaca ({got}) of "
                                        f"{lot['quantity']}; not booked - book it by hand",
                                  key="liq-mixed")
        elif got == need and fills:
            matched.append((sess, fills))
        elif got:
            # S2: not terminal - Alpaca may sell the rest later (in more orders, even on a
            # later day); re-checked every pass and booked once it adds up. An order that
            # gave this lot nothing (canceled unfilled, used by an older lot) is no sale.
            partial += sign * got
            await _alert_once(sess, f"Alpaca has liquidated {got} of the {need} delivered QQQ "
                                    f"shares so far; booked once the whole lot is sold, or "
                                    f"book it by hand", key="liq-partial")
    extra = sum(v for v in left.values() if v > 0)
    account_qqq = int((positions.get("QQQ") or {}).get("qty") or 0)
    if not sessions and account_qqq == 0 and int(app_net.get("QQQ", 0)) == 0:
        return      # every lot closed and both flat: a later sale isn't the app's (another
        #             tool's QQQ); a kill's tagged trade moves app_net too, so not this
    if extra:                                                                      # S3
        closed = "" if sessions else " (the lots were already closed: a double close)"
        await _alert_once(anchor, f"Alpaca liquidated {extra} QQQ shares beyond the delivered "
                                  f"lots{closed}; not booked - check the account", key="liq-excess")
        return
    kill_extra = sum(v for v in kleft.values() if v > 0)
    if not sessions and kill_extra:            # with open lots book_kill_share_sales alerts
        await _alert_once(anchor, f"the kill switch traded {kill_extra} QQQ shares after the "
                                  f"delivered lots were closed (a double close); not booked - "
                                  f"check the account", key="liq-kill-extra")
    if not matched:
        return
    # What booking these lots takes off the ledger: Alpaca's untagged fills only (a mixed
    # lot's kill part is a tagged order the ledger already nets).
    signed = sum((1 if lots[s["id"]]["side"] == "buy" else -1)
                 * sum(f["quantity"] for f in fills if f.get("source") != "kill_switch")
                 for s, fills in matched)
    # the ledger still counts every shares_open lot whole: take out the matched lots and
    # what Alpaca already sold from lots it can't book, so those never block a whole one
    expect = int(app_net.get("QQQ", 0)) - signed - partial
    if account_qqq != expect:                                                      # S5
        for sess, _ in matched:
            await _alert_once(sess, f"Alpaca's liquidation matches the lot, but the account "
                                    f"holds {account_qqq:+d} QQQ against the app's "
                                    f"{expect:+d}; not booked", key="liq-account")
        return
    for sess, fills in matched:                                                    # S1
        source = ("mixed" if {f.get("source") for f in fills} == {"kill_switch",
                                                                  "alpaca_liquidation"}
                  else "alpaca_liquidation")
        try:
            row, done = await store.book_share_close(sess["id"], fills, source, now)
        except Exception as exc:  # noqa: BLE001 - one lot must not block the others
            logger.exception("QQQ Alpaca share-liquidation booking failed for %s",
                             sess["session_date"])
            await _alert_once(sess, f"Alpaca's share liquidation not booked: {exc}",
                              key="liq-book")
            continue
        if done:
            await _journal(sess, f"{_who(sess)} {sess['session_date']}: {row['reason']}")
            try:
                from app.services.alerts import send_alert
                await send_alert("qqq_spread", f"{_who(sess)} {sess['session_date']}: "
                                 f"{row['reason']}", None)
            except Exception:  # noqa: BLE001
                logger.exception("QQQ share-liquidation alert failed")


async def reconcile_pending_qqq_expiries(*, now: datetime | None = None) -> None:
    """One pass over every past QQQ session that may hold expired legs."""
    now = now or datetime.now(timezone.utc)
    from app.strategies.qqq_credit_spread import hand_closes
    for key in hand_closes.BOOKS_CLOSES_FOR:      # a spread the user closed at Alpaca (part H)
        try:
            await hand_closes.run_pass(key, now)
        except Exception:  # noqa: BLE001 - one strategy's days must not hold up the other's
            logger.exception("The check for closes at Alpaca failed for %s", key)
    for sess in await _all(store.expiry_candidates, now.astimezone(L.ET).date()):
        if not eligible(sess, now):
            continue
        try:
            await reconcile_qqq_expiry(sess, now=now)
        except Exception:  # noqa: BLE001 - one session must not block the others
            logger.exception("QQQ expiry reconciliation failed for %s", sess["session_date"])
    try:        # ADR-0022 §8: Alpaca's own forced sale of delivered shares (PR C; before the kill's: a mixed close settles first)
        await book_alpaca_share_liquidations(now)
    except Exception:  # noqa: BLE001
        logger.exception("QQQ Alpaca share-liquidation booking failed")
    try:        # a kill switch's share sale that wasn't booked at the kill (retry)
        await book_kill_share_sales(now)
    except Exception:  # noqa: BLE001
        logger.exception("QQQ kill-switch share-sale booking failed")
    try:        # the kill's share close deferred to the open, and its watchdog (BACKEND; after the bookings above)
        from app.engine.kill_share_close import run_pass
        await run_pass(now)
    except Exception:  # noqa: BLE001
        logger.exception("QQQ kill share close pass failed")
    try:        # legs a kill left open whose close filled since (BACKEND; after the bookings above)
        from app.engine.kill_records import recheck
        await recheck()
    except Exception:  # noqa: BLE001
        logger.exception("Kill records re-check failed")
    try:
        await alert_open_shares(now)
    except Exception:  # noqa: BLE001
        logger.exception("QQQ open-shares morning alert failed")


# --- delivered shares still open (ADR-0022 §9, §10) -----------------------------------
SHARES_ALERT_FROM = (9, 0)            # ET, each session day
XSP_BUYING_POWER_NOTE = ("Open QQQ shares can reduce the account's buying power and may "
                         "block the XSP entry on the same Alpaca account.")


_ACCOUNT_KEPT = 30.0          # s: the banner is read every few seconds by every open page
_account_seen: tuple[float, float | None] | None = None


async def _account_shares(*, fresh: bool = False) -> float | None:
    """The account's QQQ shares at Alpaca now (signed), or None when that can't be read. The banner is
    part of the strategy list, so for it a slow Alpaca costs one short wait, then nothing until the kept
    answer is too old: also "can't be read" is kept."""
    global _account_seen
    if not fresh and _account_seen is not None and time.monotonic() - _account_seen[0] < _ACCOUNT_KEPT:
        return _account_seen[1]
    try:
        rows = await asyncio.wait_for(ac.request("GET", "/v2/positions"), 5.0 if fresh else 1.5)
        if not isinstance(rows, list):              # an unreadable answer is never "no shares"
            raise ValueError("Alpaca's positions can't be read")
        held: float | None = 0.0
        for p in rows:
            if p.get("symbol") == "QQQ":
                held = -abs(float(p["qty"])) if p.get("side") == "short" else float(p["qty"])
    except Exception as exc:  # noqa: BLE001 - then the text says "check Alpaca"
        logger.warning("QQQ shares: the account can't be read for the message: %r", exc)
        held = None
    _account_seen = (time.monotonic(), held)
    return held


def _shares_of(sess: dict) -> int:
    return int(((sess["data"].get("expiry") or {}).get("shares")) or 0)


async def share_advice(*, fresh: bool = True) -> str:
    """The one advice for the open share lots of all QQQ spreads together, each lot named. Never
    raises: what can't be read makes it "check Alpaca"."""
    try:
        lots = [s for s in await _all(store.shares_open_sessions) if _shares_of(s)]
    except Exception:  # noqa: BLE001
        logger.exception("The open QQQ share days can't be read for the message")
        return store.shares_advice()
    total = sum(_shares_of(s) for s in lots)
    parts = ", ".join(f"{_shares_of(s):+d} from {_who(s)} {s['session_date']}" for s in lots)
    text = store.shares_advice(total, await _account_shares(fresh=fresh))
    return f"Open days together: {parts}; in all {store.signed(total)}. {text}" if len(lots) > 1 else text


def _lot_message(n: int, day, spread: str, advice: str) -> str:
    return (f"{n:+d} QQQ shares delivered by the {day} {spread} aren't booked as closed. "
            f"{advice} {XSP_BUYING_POWER_NOTE}")


async def delivered_shares() -> list[dict]:
    """The dashboard banner's source: QQQ share lots delivered at an expiry and still
    open (a ``shares_open`` session), signed (short < 0). [] when flat."""
    out = []
    held = [s for s in await _all(store.shares_open_sessions) if _shares_of(s)]
    advice = await share_advice(fresh=False) if held else ""
    for sess in held:
        n, day = _shares_of(sess), str(sess["session_date"])
        out.append({"symbol": "QQQ", "quantity": n, "since": day, "session_date": day,
                    "strategy_key": sess["strategy_key"], "advice": advice,
                    "message": _lot_message(n, day, _spread(sess), advice)})
    for sess in await _all(store.held_pin_sessions):
        # A pin day before the broker's booking: shares MAY be delivered (the evening
        # that matters for the next morning's XSP entry).
        n = int(sess["data"]["held_to_expiry"]["expected_shares"])
        day = str(sess["session_date"])
        out.append({"symbol": "QQQ", "quantity": n, "since": day, "session_date": day,
                    "strategy_key": sess["strategy_key"], "expected": True,
                    "message": (f"{n:+d} QQQ shares may be delivered from the {day} "
                                f"{'' if sess['strategy_key'] == KEY else 'QQQ edge '}pin day "
                                f"(the broker books it the next morning). "
                                f"{XSP_BUYING_POWER_NOTE}")})
    return out


async def alert_open_shares(now: datetime) -> None:
    """§10A: one alert each session morning (from 09:00 ET) for all open lots together, persisted on
    their rows so restarts and the 300 s loop never repeat it the same day. One for all: two alerts
    could make the user trade the same shares twice."""
    et = now.astimezone(L.ET)
    if L.session_plan(et.date()) is None or (et.hour, et.minute) < SHARES_ALERT_FROM:
        return
    today = et.date().isoformat()
    due = []
    for sess in await _all(store.shares_open_sessions):
        exp = sess["data"].get("expiry") or {}
        n = int(exp.get("shares") or 0)
        if not n or sess["data"].get("shares_alert_day") == today:
            continue
        try:       # booked (and alerted) this same session day: that alert counts
            booked = datetime.fromisoformat(str(exp.get("booked_at")))
            if booked.astimezone(L.ET).date().isoformat() == today:
                continue
        except (TypeError, ValueError):
            pass
        sess["data"]["shares_alert_day"] = today
        await store.save(sess)
        due.append(sess)
    if not due:
        return
    advice = await share_advice()
    if len(due) == 1:
        text = _lot_message(_shares_of(due[0]), due[0]["session_date"], _spread(due[0]), advice)
    else:
        text = f"QQQ shares delivered by several days aren't booked as closed. {advice} {XSP_BUYING_POWER_NOTE}"
    from app.services.alerts import send_alert
    await send_alert("qqq_spread", text, {"shares": sum(_shares_of(s) for s in due),
                                          "session_date": str(due[-1]["session_date"])})


async def monitor_qqq_expiries(interval: float = INTERVAL) -> None:
    """Keep reading delayed paper activities. Startup recovery runs the first pass."""
    while True:
        await asyncio.sleep(interval)
        try:
            await reconcile_pending_qqq_expiries()
        except Exception:  # noqa: BLE001
            logger.exception("QQQ expiry reconciliation pass failed")
