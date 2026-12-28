"""A QQQ spread that was closed at Alpaca, not by the app (part H).

The user closes positions at Alpaca. Such an order has no app tag, so the app's own count goes on
showing the spread. This module finds those orders, says whether they explain what happened to the
day's position leg by leg, and books the day when they do.

* The whole spread, both legs: the day is booked at Alpaca's real prices (``store.book_hand_close``).
* Anything else (a part, one leg, mixed with Alpaca's own close, the user's own trades in the same
  contracts, a price that is missing): the day is only marked "closed at Alpaca, not booked yet",
  with one alert and no profit figure. It never keeps the result of a held spread.

The proof is always filled orders. An empty account proves nothing after the close, because
contracts also disappear by expiring. A failed read raises: it never means that nothing was closed.
Every function takes the strategy's key from the day or its caller, never from a constant."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from math import isfinite

from app.broker import alpaca_client as ac
from app.broker.alpaca_client import is_app_owned, occ_unpadded
from app.broker.ledger import (FINAL_STATUSES, OPEN_STATUSES, _parse_ts, contract_orders,
                               is_broker_expiration_close, option_past_close)
from app.qqq_keys import QQQ_RECORD_KEYS
from app.strategies.qqq_credit_spread import store

logger = logging.getLogger("trading.qqq_spread.hand_closes")

# Whose days are checked and booked here. Range-edge's switch reads this line as text, without
# importing the file, and refuses without its key in it: keep it a plain tuple of texts.
BOOKS_CLOSES_FOR = ("qqq_credit_spread", "qqq_range_edge")
NOT_BOOKED = "closed at Alpaca, not booked yet"
CHECKED = ("open", "closing", "expiry_pending", "error")
ENDED = FINAL_STATUSES | {"done_for_day"}     # an order in any other state can still fill
WAIT_AFTER_CLOSE = timedelta(minutes=30)     # how long a working order holds up the 16:04 step
# Days noticed in this process, before the 16:04 step marks the row: what was closed so far.
_seen: dict[tuple[str, date], dict] = {}
_EVER = datetime.min.replace(tzinfo=timezone.utc)
_alerted: set[tuple[int, str]] = set()


@dataclass
class Fill:
    order_id: str                  # the parent order, as Alpaca lists it
    leg_id: str                    # the leg's own id: what a FILL activity names
    role: str                      # "short" or "long"
    qty: int
    price: float | None
    at: datetime


@dataclass
class Found:
    """``state``: "none" (nothing was closed by hand), "wait" (an order still works, or can't be
    judged yet), "refused" (``why``: not explained, a person must look) or "closed"."""
    state: str
    why: str = ""
    fills: list[Fill] = field(default_factory=list)
    counted: bool = False          # ``fills`` surely are the closes of the app's spread, although a
    #                                part of it is still missing, or a price

    def qty(self, role: str) -> int:
        return sum(f.qty for f in self.fills if f.role == role)

    def price(self, role: str) -> float | None:
        fills = [f for f in self.fills if f.role == role]
        if not fills or any(f.price is None for f in fills):
            return None
        return round(self.cost(role) / self.qty(role), 4)

    def cost(self, role: str) -> float:
        """Quantity times price over all its fills, not rounded: the average alone can be a cent off."""
        return sum(f.qty * f.price for f in self.fills if f.role == role)


def _parts(order: dict) -> list[dict]:
    return order.get("legs") or [order]


def _whole(value) -> int | None:
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return None
    return int(n) if isfinite(n) and n >= 0 and n == int(n) else None


def judge(orders: list[dict], *, short: str, long: str, opened_at: datetime,
          held: dict[str, int], account: dict[str, int] | None,
          booked: frozenset[str] | set[str] = frozenset()) -> Found:
    """What the account's ``orders`` say about a spread the app opened at ``opened_at``.

    ``held``: the contracts the app still counts, {"short": n, "long": n}, both positive.
    ``account``: the account's signed position in the two contracts ({"short": -n, "long": n}), or
    None once the contracts' last session is over: then it can't confirm anything.
    ``booked``: leg ids an earlier pass booked. They are no longer in ``held``."""
    role_of = {occ_unpadded(short): "short", occ_unpadded(long): "long"}
    closing = {"short": "buy", "long": "sell"}
    fills: list[Fill] = []
    working = others = started = False
    no_price = doubt = ""
    if account is not None and account["short"] <= -held["short"] and account["long"] >= held["long"]:
        return Found("none")                           # the app's spread is still there, whole
    for order in orders:
        if is_app_owned(order.get("client_order_id")) or is_broker_expiration_close(order):
            continue                                   # counted elsewhere: never twice
        for part in _parts(order):
            role = role_of.get(occ_unpadded(part.get("symbol") or ""))
            if role is None:
                continue
            states = {str(o.get("status") or "") for o in (part, order)} - {""}
            qty = _whole(part.get("filled_qty"))
            at = _parse_ts(part.get("filled_at") or order.get("filled_at")
                           or part.get("updated_at") or order.get("updated_at"))
            leg_id = str(part.get("id") or order.get("id") or "")
            if qty == 0 and not states - ENDED or leg_id in booked:
                continue
            # First of all: could this be a close of the app's spread? The user's other trades in the
            # same contracts never turn a held day into a closed one.
            close = part.get("side") == closing[role] and not (at is not None and at <= opened_at)
            if not states or states - ENDED:               # also a state the app doesn't know
                working = True                         # it can still fill: judge it when it has ended
                started = started or (close and qty != 0)
                continue
            if not close:
                others = True
                continue
            if qty is None:
                doubt = doubt or f"order {order.get('id')} has an unreadable quantity"
                continue
            if "replaced" in states:
                doubt = doubt or (f"order {order.get('id')} was replaced after a part had filled, and "
                                  f"it isn't clear where that part is counted")
                continue
            if not leg_id or at is None:
                doubt = doubt or f"order {order.get('id')} has no id or fill time"
                continue
            try:
                price = float(part.get("filled_avg_price"))
            except (TypeError, ValueError):
                price = -1.0
            if not isfinite(price) or price <= 0:            # nothing trades at 0: it isn't known
                price = None
                no_price = f"order {order.get('id')} has a fill without a price"
            fills.append(Fill(str(order.get("id")), leg_id, role, qty, price, at))
    if doubt:
        return Found("refused", doubt)
    if not fills and not started:
        return Found("none")
    if working:
        return Found("wait", "an order in these contracts is still working", fills)
    if others:
        return Found("refused", "the account has other trades in the same contracts, so the app's "
                                "part can't be told apart", fills)
    found = Found("refused" if no_price else "closed", no_price, sorted(fills, key=lambda f: f.at),
                  counted=True)
    for role in ("short", "long"):
        if found.qty(role) > held[role]:
            return Found("refused", f"{found.qty(role)} {role} contracts were closed at Alpaca, but "
                                    f"the app holds {held[role]}", found.fills)
    if account is not None:
        want = {"short": -(held["short"] - found.qty("short")),
                "long": held["long"] - found.qty("long")}
        if account != want:
            return Found("refused", f"after these closes the account should hold short "
                                    f"{-want['short']} / long {want['long']}, but it holds short "
                                    f"{-account['short']} / long {account['long']}", found.fills)
    return found


async def _account(short: str, long: str) -> dict[str, int]:
    rows = await ac.request("GET", "/v2/positions")
    if not isinstance(rows, list):                     # an unreadable reply is never "flat"
        raise ValueError("Alpaca's positions can't be read")
    out = {"short": 0, "long": 0}
    for p in rows:
        for role, sym in (("short", short), ("long", long)):
            if occ_unpadded(p.get("symbol") or "") == occ_unpadded(sym):
                qty = abs(int(float(p.get("qty") or 0)))
                out[role] = -qty if p.get("side") == "short" else qty
    return out


async def look(sess: dict, *, now: datetime, refresh: bool) -> Found:
    """What happened to this day's spread at Alpaca, from its orders."""
    data = sess["data"]
    sig = data.get("signal") or {}
    records = await store.leg_records(data.get("trade_ids") or {})
    if not sig or set(records) != {"sell", "buy"} or any(r["status"] != "open"
                                                         for r in records.values()):
        return Found("none")
    short, long = sig["short_symbol"], sig["long_symbol"]
    held = {"short": int(records["sell"]["quantity"] or 0), "long": int(records["buy"]["quantity"] or 0)}
    over = option_past_close(short, now)

    async def read(again: bool) -> tuple[Found, list[dict]]:
        orders = await contract_orders({short, long}, refresh=again)
        opened = _opened(orders, short, long)
        if opened is None:
            # The app's own entry can't be placed in time. Without closes in these contracts that
            # changes nothing; with one, the day must not pass as held.
            seen = judge(orders, short=short, long=long, opened_at=_EVER, held=held, account=None)
            if seen.state != "none":
                seen = Found("refused", "the app's own entry has no fill time at Alpaca", seen.fills)
            return seen, orders
        return judge(orders, short=short, long=long, opened_at=opened, held=held,
                     account=None), orders
    found, orders = await read(refresh)
    if found.state not in ("closed", "refused"):
        return found
    if not over:                                       # only now it is worth asking for more
        account = await _account(short, long)
        again, orders = await read(True)               # a fill in between looks like a mismatch
        if again != found:
            return Found("wait", "an order filled during the check")
        if (opened := _opened(orders, short, long)) is None:
            return again
        found = judge(orders, short=short, long=long, opened_at=opened, held=held, account=account)
        if not found.counted:
            return found
    if found.counted:
        if any(_of_another(o, sess["strategy_key"]) for o, _, _ in _app_parts(orders, short, long)):
            return Found("refused", "another strategy of the app traded the same contracts", found.fills)
        if any(is_broker_expiration_close(o) and any(int(float(p.get("filled_qty") or 0))
                                                     for p in _parts(o)) for o in orders):
            return Found("refused", "Alpaca closed a part itself", found.fills)
        if (data.get("unsettled") or data.get("close_unsettled")
                or any(is_app_owned(o.get("client_order_id")) and o.get("status") in OPEN_STATUSES
                       for o in orders)):
            return Found("wait", "an order of the app's own isn't settled yet", found.fills)
        if _app_count(orders, short, long) != held:
            return Found("refused", "the app's orders and its records don't show the same number of "
                                    "contracts", found.fills)
        if not found.qty("short") == found.qty("long") == held["short"] == held["long"]:
            return Found("refused", f"closed so far: short {found.qty('short')} of {held['short']}, "
                                    f"long {found.qty('long')} of {held['long']}", found.fills,
                         counted=True)
    return found


def _app_parts(orders: list[dict], short: str, long: str):
    want = {occ_unpadded(short): "short", occ_unpadded(long): "long"}
    for o in orders:
        if is_app_owned(o.get("client_order_id")):
            for p in _parts(o):
                role = want.get(occ_unpadded(p.get("symbol") or ""))
                if role and float(p.get("filled_qty") or 0):
                    yield o, p, role


def _of_another(order: dict, key: str) -> bool:
    tag = str(order.get("client_order_id"))
    return any(tag.startswith(ac.tag(f"{k}-")) for k in QQQ_RECORD_KEYS if k != key)


def _opened(orders: list[dict], short: str, long: str) -> datetime | None:
    """The app's first fill in these contracts."""
    times = [_parse_ts(p.get("filled_at") or o.get("filled_at") or o.get("updated_at"))
             for o, p, _ in _app_parts(orders, short, long)]
    return min(times) if times and None not in times else None


def _app_count(orders: list[dict], short: str, long: str) -> dict[str, int]:
    out = {"short": 0, "long": 0}
    for _, p, role in _app_parts(orders, short, long):
        opens = (p.get("side") == "sell") == (role == "short")
        out[role] += int(float(p["filled_qty"])) * (1 if opens else -1)
    return out


async def check_day(key: str, day: date, *, now: datetime, refresh: bool = True,
                    final: bool = False) -> str:
    """Look at one day and act on it: "none", "wait", "booked" or "noted".

    ``final``: the 16:04 step or a later one. A day that can't be booked then becomes an error day
    with no profit figure; before that it is only shown and alerted, and goes on as it is."""
    from app.strategies.qqq_credit_spread.runner import _close_u_lock
    async with _close_u_lock(key, day):
        sess = await store.get_session(key, day)
        if not _checked(sess):
            _seen.pop((key, day), None)
            return "none"
        found = await look(sess, now=now, refresh=refresh)
        if found.state == "none":
            _seen.pop((key, day), None)
            return "none"
        if found.state == "wait" and not (final and _waited(sess, now)):
            return "wait"
        if found.state == "closed":
            row = await store.book_hand_close(sess, _closes(found), now)
            if row is None:
                return "wait"                          # the row changed meanwhile: look again
            _seen.pop((key, day), None)
            await _tell(sess, "booked", row["reason"], info=True)
            return "booked"
        why = found.why
        if final and not str(sess.get("reason") or "").startswith(NOT_BOOKED):
            if not await store.mark_hand_close(sess, f"{NOT_BOOKED}: {why}", _so_far(found)):
                return "wait"
        _seen[(key, day)] = _so_far(found)
        alone = await _unprotected(sess, found, now)
        # The pin check doesn't see such a day, so what went into the expiry is said here: in the
        # same alert, or in one of its own when the close was already told during the day.
        left = await _left(sess, found) if final else ""
        what, bare = f"{found.qty('short')}/{found.qty('long')}", BUY_BACK in alone
        told = await _tell(sess, f"{what}:unprotected" if bare else what, f"{NOT_BOOKED} ({why}).{alone} The app "
                           f"shows no result for this day; book it by hand.{left}")
        if bare:                                       # the same without the warning says nothing new
            await _tell(sess, what, "", silent=True)
        if left:
            await _tell(sess, "left", left.strip(), silent=told)
        return "noted"


BUY_BACK = "Buy it back at Alpaca"


async def _unprotected(sess: dict, found: Found, now: datetime) -> str:
    """The user is told to buy only what the account, read now, shows as a short without its long:
    any other purchase would open a new position. "" also once the contracts can't be traded any more
    (``_left`` says then what went into the expiry)."""
    sig = sess["data"]["signal"]
    if option_past_close(sig["short_symbol"], now):
        return ""
    try:
        account = await _account(sig["short_symbol"], sig["long_symbol"])
    except Exception as exc:  # noqa: BLE001 - the alert must go out all the same
        logger.warning("The account can't be read for the alert about a close at Alpaca: %r", exc)
        return (" Check at once at Alpaca whether the short option is still open without the long that "
                "protects it.") if found.qty("long") > found.qty("short") or not found.counted else ""
    short, long = max(0, -account["short"]), max(0, account["long"])
    return (f" THE SHORT OPTION IS NOT PROTECTED: the account holds short {short} / long {long}. "
            f"{BUY_BACK} ({short - long}).") if short > long else ""


async def _left(sess: dict, found: Found) -> str:
    """What went into the expiry although a part was closed: it can turn into QQQ shares, and no
    later step reports them for a day that isn't booked. "" when nothing was left."""
    after = ("QQQ shares may be delivered the next morning, and the app won't report or close them: "
             "check the account at Alpaca.")
    if not found.counted:
        return f" It isn't clear whether contracts were still held at the close. If so, {after}"
    records = await store.leg_records(sess["data"].get("trade_ids") or {})
    left = {role: max(0, int(records[side]["quantity"] or 0) - found.qty(role))
            for role, side in (("short", "sell"), ("long", "buy")) if side in records}
    return (f" By the orders at Alpaca, short {left.get('short', 0)} / long {left.get('long', 0)} contracts "
            f"were still held at the close. {after}") if any(left.values()) else ""


def _so_far(found: Found) -> dict:
    """What surely was closed; nothing when the orders can't tell."""
    return {role: found.qty(role) if found.counted else 0 for role in ("short", "long")}


async def unbooked(key: str) -> dict[date, dict]:
    """{day: contracts closed so far} of the days that were closed at Alpaca and aren't booked: no
    total may count them as $0, and no screen may show the closed contracts as held."""
    out = {day: closed for (k, day), closed in _seen.items() if k == key}
    for day, data in await store.days_marked(key, NOT_BOOKED):
        out[day] = data.get("hand_close_so_far") or {"short": 0, "long": 0}
    return out


def _checked(sess: dict | None) -> bool:
    return sess is not None and sess["status"] in CHECKED and (
        sess["status"] != "error" or _may_correct(sess))


def _may_correct(sess: dict) -> bool:
    from app.strategies.qqq_credit_spread.expiry import AFTER_CLOSE_REASON, STALE_REASON_PREFIX
    return str(sess.get("reason") or "").startswith(
        (NOT_BOOKED, AFTER_CLOSE_REASON, STALE_REASON_PREFIX))


def _waited(sess: dict, now: datetime) -> bool:
    from app.strategies.qqq_credit_spread.expiry import _close
    close = _close(sess["session_date"])
    return close is not None and now >= close + WAIT_AFTER_CLOSE


def _closes(found: Found) -> dict:
    return {"short": found.price("short"), "long": found.price("long"), "qty": found.qty("short"),
            "cost": {role: found.cost(role) for role in ("short", "long")},
            "at": max(f.at for f in found.fills),
            "orders": [{"order_id": f.order_id, "leg_id": f.leg_id, "role": f.role, "quantity": f.qty,
                        "price": f.price, "time": f.at.isoformat()} for f in found.fills]}


def _who(sess: dict) -> str:
    """How the texts name the day's spread: the one place for it."""
    from app.strategies.qqq_credit_spread import expiry
    return f"{expiry._who(sess)} {sess['session_date']}"


async def _tell(sess: dict, what: str, message: str, *, info: bool = False, silent: bool = False) -> bool:
    """Alert and journal line under the day's own strategy. Once per day and situation, also over
    a restart. True when it was told now. ``silent``: only remember it, another alert said it."""
    message = f"{_who(sess)}: {message}"
    if (sess["id"], what) in _alerted:
        return False
    _alerted.add((sess["id"], what))
    try:
        if not await store.note_expiry_alert(sess["id"], f"hand-close:{what}"):
            return False
    except Exception:  # noqa: BLE001 - tell twice rather than not at all
        logger.exception("The alert about a close at Alpaca could not be recorded")
    if silent:
        return True
    (logger.info if info else logger.warning)(message)
    try:
        from app.services.alerts import send_alert
        await send_alert("qqq_spread", message, {"session_date": str(sess["session_date"]),
                                                 "strategy_key": sess["strategy_key"]})
    except Exception:  # noqa: BLE001 - an alert channel must not stop the booking
        logger.exception("The alert about a close at Alpaca failed")
    try:
        from app.services.journal import log_event
        await log_event(message, level="info" if info else "error", category="trade",
                        strategy_key=sess["strategy_key"])
    except Exception:  # noqa: BLE001
        logger.exception("The journal line about a close at Alpaca failed")
    return True


def shown(key: str, day: date, status: str, reason: str | None, data: dict | None) -> dict:
    """``closed_outside`` for the screen: as soon as it is noticed, and for good once booked."""
    if (data or {}).get("hand_close"):
        return {"closed_outside": True}
    if (key, day) in _seen or (status == "error" and str(reason or "").startswith(NOT_BOOKED)):
        return {"closed_outside": True, "closed_outside_booked": False}
    return {}


async def run_pass(key: str, now: datetime) -> None:
    """Every five minutes: a day that is held now, and days marked "not booked yet". Days waiting
    for their expiry are looked at by the expiry reconciler itself, before it books them."""
    from app.strategies.qqq_credit_spread import logic as L
    today = now.astimezone(L.ET).date()
    for day in [d for k, d in _seen if k == key]:         # booked by hand meanwhile: no longer "not booked"
        if not _checked(await store.get_session(key, day)):
            _seen.pop((key, day), None)
    for sess in await store.expiry_candidates(key, today):
        day = sess["session_date"]
        marked = sess["status"] == "error" and str(sess["reason"]).startswith(NOT_BOOKED)
        if not (marked and (today - day).days <= 7 or
                sess["status"] in ("open", "closing") and day == today):
            continue
        try:
            await check_day(key, day, now=now, final=marked)
        except Exception as exc:  # noqa: BLE001 - unreadable: the next pass tries again
            logger.warning("The check for a close at Alpaca failed for %s: %r", day, exc)
