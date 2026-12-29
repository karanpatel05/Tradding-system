"""App-owned position ledger. The Alpaca paper account is shared, so positions/orders are
derived only from orders whose client_order_id carries the `tsys-` tag (fills of those
orders and their nested children), never from the account's raw positions."""
from __future__ import annotations

import asyncio
import copy
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from app.qqq_keys import QQQ_RECORD_KEYS
from app.broker.alpaca_client import AlpacaError, is_app_owned, occ_unpadded, request

logger = logging.getLogger("trading.broker.ledger")

_PAGE = 500
# No fixed cap on how many orders the history may hold (user decision 2026-12-08). Paging
# stops at the short last page; only a page that makes no progress fails closed.


class LedgerIncomplete(AlpacaError):
    """The app's order history could not be read in full (page cap hit). An AlpacaError so
    every caller treats it like an unreadable broker: fail closed, never act on a partial
    ledger (a dropped old fill can show a phantom position)."""

    def __init__(self, message: str):
        super().__init__(0, message)


def is_broker_expiration_close(o: dict) -> bool:
    """An order Alpaca placed itself to close expiring options it judged the account
    could not carry through exercise/assignment (its 0DTE risk close, from 15:45 ET for
    broad-based ETFs such as QQQ). It has an untagged client id, so without this the app
    ledger would keep showing the closed legs forever (2026-12-03: 51 QQQ spreads)."""
    return o.get("origin") == "broker" and o.get("broker_reason") == "options_expiration"


async def _page_orders(status: str, *, account_symbol: str | None = None,
                       after: str | None = None) -> tuple[list[dict], str | None, int]:
    """Every parent order (children nested) Alpaca returns for these filters, newest
    first, paged by ``until``; plus the newest submitted_at seen and the page count.

    There is no limit on the number of orders. A short page (fewer than ``_PAGE``,
    including an empty one) ends the read. A full page that makes no progress (no order
    not already seen, no timestamp to page from, or a cursor that doesn't move back in
    time) raises LedgerIncomplete: callers never act on a partial history, and a broken
    reply can't loop forever."""
    out: list[dict] = []
    seen: set[str] = set()
    until: str | None = None
    newest: str | None = None
    pages = 0
    while True:
        params = {"status": status, "nested": "true", "limit": _PAGE, "direction": "desc"}
        if account_symbol:
            params["symbols"] = account_symbol
        if after:
            params["after"] = after
        if until:
            params["until"] = until
        page = await request("GET", "/v2/orders", params=params) or []
        pages += 1
        fresh = [o for o in page if o.get("id") not in seen]
        for o in fresh:
            seen.add(o.get("id"))
            out.append(o)
            ts = o.get("submitted_at") or o.get("created_at")
            if ts and (newest is None or str(ts) > newest):
                newest = str(ts)
        if len(page) < _PAGE:
            return out, newest, pages
        nxt = page[-1].get("submitted_at") or page[-1].get("created_at")
        at, prev = _parse_ts(nxt), _parse_ts(until) if until else None
        if not fresh or at is None or (prev is not None and at >= prev):
            what = account_symbol or "app order"
            logger.error("Alpaca order paging made no progress after %d pages (%d orders); "
                         "refusing to use a partial %s history", pages, len(out), what)
            raise LedgerIncomplete(f"{what} history paging made no progress; incomplete")
        until = nxt


async def account_open_orders() -> list[dict]:
    """Every open order of the whole account, the app's and anybody else's, legs nested. Raises
    when the list can't be read in full."""
    return (await _page_orders("open"))[0]


# An order in one of these states never changes again (``done_for_day`` can resume).
FINAL_STATUSES = {"filled", "canceled", "expired", "rejected", "replaced"}
# Re-read this far behind the incremental boundary: an order submitted just before the
# last read can surface late, and a merge by id makes the overlap harmless.
_REFETCH_MARGIN = timedelta(days=1)


def _final(o: dict) -> bool:
    return o.get("status") in FINAL_STATUSES and all(_final(l) for l in o.get("legs") or [])


def _settled_broker_close(o: dict) -> bool:
    """One of Alpaca's own options-expiration risk closes from before today (New York):
    its options have expired, so it can't change any more, whatever status Alpaca still
    reports (2026-12-23: one from 12-02 on the live account, from the stopped
    spreadlive daemon, kept every history read paging from 12-02)."""
    if not is_broker_expiration_close(o):
        return False
    t = _ts(o)
    if t is None:
        return False
    from zoneinfo import ZoneInfo
    ny = ZoneInfo("America/New_York")
    return t.astimezone(ny).date() < datetime.now(ny).date()


def _ts(o: dict) -> datetime | None:
    return _parse_ts(o.get("submitted_at") or o.get("created_at"))


@dataclass
class _HistoryCache:
    """The app's tagged parents and Alpaca's expiration closes, by id (this process).

    The first read pages the whole order history once. Later reads fetch only orders
    submitted after the oldest one still able to change (or the newest seen, if all
    are final), less a margin, and replace those by id. A final order can't change, so
    every read returns exactly what a full re-read would, at the cost of the recent
    tail only (the kill switch and the ledger stay fresh; no read grows with history)."""
    orders: dict[str, dict] = field(default_factory=dict)
    live: set[str] = field(default_factory=set)           # ids that can still change
    outside: dict[str, dict] = field(default_factory=dict)   # other option orders of the account
    rows: list[dict] | None = None                        # newest first; None: re-sort
    newest: datetime | None = None
    loaded: bool = False
    account: str | None = None            # the API key id the cache was read with
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def clear(self) -> None:
        self.orders, self.live, self.rows, self.outside = {}, set(), None, {}
        self.newest, self.loaded = None, False

    def put(self, o: dict) -> None:
        oid = o["id"]
        if self.orders.get(oid) == o:
            return
        self.orders[oid] = o
        done = _final(o) or _settled_broker_close(o)
        (self.live.discard if done else self.live.add)(oid)
        self.rows = None

    def sorted_rows(self) -> list[dict]:
        if self.rows is None:
            # By parsed time: Alpaca's fractional seconds vary in length, so a string
            # sort can misorder same-second orders (1 s entry re-pricing).
            self.rows = sorted(self.orders.values(), key=lambda o: _ts(o) or _EPOCH,
                               reverse=True)
        return self.rows

    def boundary(self) -> str | None:
        """``after`` for the next read, or None for a full read."""
        if not self.loaded:
            return None
        live = [_ts(self.orders[i]) for i in self.live]
        if any(t is None for t in live):
            return None                       # an unplaceable open order: read it all
        points = [t for t in live if t is not None]
        if self.newest is not None:
            points.append(self.newest)
        if not points:
            return None
        return (min(points) - _REFETCH_MARGIN).astimezone(timezone.utc).isoformat()


_history = _HistoryCache()
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
# An app order still working this long keeps every read paging from it forward.
_OLD_OPEN_WARNING = timedelta(days=7)


def reset_history_cache() -> None:
    """Forget the cached order history (tests; a full read follows)."""
    global _history
    _history = _HistoryCache()


def _wanted(o: dict) -> bool:
    return is_app_owned(o.get("client_order_id")) or is_broker_expiration_close(o)


async def _cached_history(*, copy_rows: bool = True) -> list[dict]:
    """App-tagged parents and broker expiration closes, newest first. Deep copies,
    unless ``copy_rows`` is False: then the cached dicts themselves, for the ledger's
    own read-only walks (never handed to a caller that could change them)."""
    # Deliberately exempt from monitor_request's no-cache-write rule (CODE REVIEWER, #204):
    # this cache is an exact mirror of Alpaca's order history, and keeping it is what
    # bounds every later read (one full load per process, then the recent tail). The
    # monitor reads it like the app, so its positions and today's orders stay fresh.
    from app.config import get_settings
    cache = _history
    async with cache.lock:
        account = get_settings().apca_api_key_id or ""
        if cache.account != account:              # other credentials: another account
            cache.clear()
            cache.account = account
        after = cache.boundary()
        bound = _parse_ts(after) if after else None
        if bound is not None and datetime.now(timezone.utc) - bound > _OLD_OPEN_WARNING:
            _log_once(logging.WARNING, ("old-open", after[:10]),
                      "Ledger: an app order open since %s keeps the order-history read "
                      "window open (reads page from it forward)", after[:10])
        page, newest, pages = await _page_orders("all", after=after)
        if after is None:
            cache.clear()
            logger.info("Ledger: full order history read, %d pages, %d orders (%d the "
                        "app's or Alpaca expiration closes)", pages, len(page),
                        sum(1 for o in page if _wanted(o)))
        for o in page:
            if o.get("id") and _wanted(o):
                cache.put(o)
            elif o.get("id") and any(_OCC.match(s) for s in _order_symbols(o)):
                cache.outside[o["id"]] = o
        seen = _parse_ts(newest) if newest else None
        if seen is not None and (cache.newest is None or seen > cache.newest):
            cache.newest = seen
        cache.loaded = True
        rows = list(cache.sorted_rows())
    return copy.deepcopy(rows) if copy_rows else rows


def _order_symbols(o: dict) -> set[str]:
    return {occ_unpadded(p.get("symbol") or "") for p in [o, *(o.get("legs") or [])]} - {""}


async def contract_orders(symbols: set[str], *, refresh: bool = True) -> list[dict]:
    """Every order of the ACCOUNT on these option contracts, whoever placed it (the app, the user
    at Alpaca, Alpaca itself), as copies. From the same read as the app's own count, so it costs no
    request of its own; ``refresh=False`` takes what the caller has just read. An order placed more
    than a day before the last read and still open then may show an older state."""
    if refresh or not _history.loaded:
        await _cached_history(copy_rows=False)
    want = {occ_unpadded(s) for s in symbols}
    return copy.deepcopy([o for o in [*_history.orders.values(), *_history.outside.values()]
                          if _order_symbols(o) & want])


async def _order_history(status: str, *, account_symbol: str | None = None,
                         broker_closes: list[dict] | None = None,
                         copy_rows: bool = True) -> list[dict]:
    """App-tagged parents, or all parents for an explicit shared-account symbol audit.

    ``broker_closes``, when given, collects Alpaca's own expiration risk closes seen in
    the same pass (never returned as app orders: the app must not cancel or adopt them).
    The full history (status "all") comes from the incremental cache."""
    if account_symbol:
        return (await _page_orders(status, account_symbol=account_symbol))[0]
    if status == "all":
        rows = await _cached_history(copy_rows=copy_rows)
    else:
        rows = (await _page_orders(status))[0]
    out: list[dict] = []
    for o in rows:
        if is_app_owned(o.get("client_order_id")):
            out.append(o)
        elif broker_closes is not None and is_broker_expiration_close(o):
            broker_closes.append(o)
    return out


async def app_orders(status: str = "all", *, broker_closes: list[dict] | None = None,
                     copy: bool = True) -> list[dict]:
    """App-owned parent orders (children nested), newest first, paged by `until`.
    ``broker_closes``: see ``_order_history`` (only the position ledger uses it).
    ``copy=False`` (the ledger's own read-only walks only) skips the deep copy of the
    whole cached history; every other caller gets copies it may change."""
    return await _order_history(status, broker_closes=broker_closes, copy_rows=copy)


# Still on the book. pending_cancel included: Alpaca's DELETE is async and the order can
# still fill (or reserve qty) until the cancel settles, so it must count as open.
OPEN_STATUSES = {"new", "accepted", "pending_new", "partially_filled", "held",
                 "accepted_for_bidding", "pending_replace", "pending_cancel", "stopped",
                 "suspended"}


def _is_open(o: dict) -> bool:
    return o.get("status") in OPEN_STATUSES


async def app_open_orders() -> tuple[list[dict], set[str]]:
    """App-owned open orders as dicts, plus the set of cancellable app-owned ids.

    Resting bracket legs of a filled tagged parent can come back with Alpaca-generated
    (untagged) client ids, so ownership is derived from tagged parents (nested=true).
    An open parent is returned whole (cancelling it cancels its legs); for a closed
    parent each open nested leg is returned on its own. mleg legs are never separate."""
    orders: list[dict] = []
    ids: set[str] = set()
    for parent in await app_orders("all", copy=False):
        legs = parent.get("legs") or []
        if _is_open(parent):
            orders.append(parent)
            ids.add(parent.get("id"))
            if parent.get("order_class") != "mleg":
                ids.update(l.get("id") for l in legs)
        elif parent.get("order_class") != "mleg":
            for leg in legs:
                if _is_open(leg):
                    orders.append(leg)
                    ids.add(leg.get("id"))
    ids.discard(None)
    return copy.deepcopy(orders), ids          # only the open ones are copied


def _qty(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _accumulate(o: dict, net: dict[str, float]) -> None:
    legs = o.get("legs") or []
    if o.get("order_class") == "mleg":
        for leg in legs:
            sign = 1 if leg.get("side") == "buy" else -1
            sym = occ_unpadded(leg.get("symbol") or "")
            if sym:
                net[sym] = net.get(sym, 0.0) + sign * _qty(leg.get("filled_qty"))
        return
    sym = occ_unpadded(o.get("symbol") or "")
    if sym:
        sign = 1 if o.get("side") == "buy" else -1
        net[sym] = net.get(sym, 0.0) + sign * _qty(o.get("filled_qty"))
    for child in legs:
        _accumulate(child, net)


_OCC = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})[CP]\d{8}$")
_ET = ZoneInfo("America/New_York")
_REGULAR_CLOSE = time(16, 0)
# Cash-settled, European index option roots: at expiry they settle to cash and the
# position simply disappears (no closing order). Equity/ETF options are NOT here: they
# are physically settled into shares, so an expired equity leg must stay visible (the
# shares are untagged and the app ledger would otherwise go quietly "flat").
# XSP is the live (cash-settled) iron fly: its expired legs drop out here, and the
# runner books them at intrinsic against the settlement value.
CASH_SETTLED_ROOTS = frozenset({"XSP", "SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW",
                                "VIX", "VIXW", "DJX", "XND", "MRUT"})


def _now() -> datetime:
    """Wall clock for expiry checks (tests pin it)."""
    return datetime.now(_ET)


def _close_on(d: date) -> time:
    """The session close for an expiry date: 13:00 ET on an early-close day, else 16:00.
    Uses the exchange calendar the iron fly strategy keeps (2026-2027); unknown dates fall
    back to 16:00, so a half day outside it only delays the drop to 16:00."""
    try:
        from app.strategies.iron_fly.calendar import close_time
        c = close_time(d)
        return c.time() if c is not None else _REGULAR_CLOSE
    except Exception:  # noqa: BLE001 - never let a calendar problem break the ledger
        return _REGULAR_CLOSE


def parse_occ_expiry(symbol: str) -> date | None:
    """The expiry date of an OCC option symbol, or None for anything else."""
    m = _OCC.match(occ_unpadded(symbol or ""))
    if not m:
        return None
    yy, mm, dd = (int(g) for g in m.groups()[1:])
    try:
        return date(2000 + yy, mm, dd)
    except ValueError:
        return None


def option_past_close(symbol: str, now: datetime | None = None) -> bool:
    """True for ANY option (cash- or physically settled) whose last trading session is
    over: expiry before today (ET), or today with that day's close passed. It can no
    longer be traded: the kill switch sends nothing for it, and its leg records stay open
    for the expiry reconciler (ADR-0022: QQQ holds every spread to expiry). Stocks: False."""
    exp = parse_occ_expiry(symbol)
    if exp is None:
        return False
    now_et = (now or _now()).astimezone(_ET)
    return exp < now_et.date() or (exp == now_et.date() and now_et.time() >= _close_on(exp))


def option_expired(symbol: str, now: datetime | None = None) -> bool:
    """True for a CASH-SETTLED index option (``CASH_SETTLED_ROOTS``) past expiry: the
    expiry date is before today (ET), or it is today and that day's close has passed.
    Such a leg held to expiry settles to cash with no closing order, so without this
    the order-fill ledger would show it held forever. Always False for stocks and for
    physically settled equity/ETF options."""
    m = _OCC.match(occ_unpadded(symbol or ""))
    if not m or m.group(1) not in CASH_SETTLED_ROOTS:
        return False
    yy, mm, dd = (int(g) for g in m.groups()[1:])
    try:
        exp = date(2000 + yy, mm, dd)
    except ValueError:
        return False
    now_et = (now or _now()).astimezone(_ET)
    return exp < now_et.date() or (exp == now_et.date() and now_et.time() >= _close_on(exp))


# A version with this line counts the saved days of every QQQ spread, range-edge's too, also when
# that strategy isn't in it. scripts/range_edge_rollback.py looks for it before a rollback.
COUNTS_RANGE_EDGE_DAYS = True


def _apply_expiry(net: dict[str, float], underlying: str, retired: dict[str, int],
                  shares: int) -> None:
    """Retire confirmed expired contracts and add delivered shares. Evidence the tagged
    fills cannot cover means the ledger is wrong somewhere: fail closed."""
    for symbol, qty in retired.items():
        raw = net.get(symbol, 0)
        if raw * qty <= 0 or abs(raw) < abs(qty):
            raise LedgerIncomplete(f"{symbol}: expiry evidence differs from tagged fills")
        net[symbol] -= qty
    net[underlying] = net.get(underlying, 0) + shares


def _parse_ts(ts: str | None) -> datetime | None:
    """An Alpaca RFC 3339 timestamp (nanoseconds allowed) as an aware datetime."""
    if not ts:
        return None
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", ts)
    if not m:
        return None
    frac = f".{m.group(2)[:6]}" if m.group(2) else ""
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz)
    except ValueError:
        return None


def _fill_date_et(ts: str | None) -> date | None:
    """ET calendar date of an Alpaca RFC 3339 timestamp."""
    at = _parse_ts(ts)
    return at.astimezone(_ET).date() if at else None


def _tagged_fill_events(orders: list[dict],
                        out: dict[str, list] | None = None) -> dict[str, list[tuple]]:
    """(fill time or None, signed qty) per (unpadded) symbol for the app's own tagged
    fills, walked exactly like ``_accumulate``."""
    out = {} if out is None else out
    for o in orders:
        legs = o.get("legs") or []
        nodes = legs if o.get("order_class") == "mleg" else [o]
        for n in nodes:
            sym = occ_unpadded(n.get("symbol") or "")
            qty = _qty(n.get("filled_qty"))
            if sym and qty:
                # A partly filled then cancelled order may have no filled_at: its last
                # update is an upper bound on when it filled.
                at = _parse_ts(n.get("filled_at") or o.get("filled_at")
                               or n.get("updated_at") or o.get("updated_at"))
                out.setdefault(sym, []).append((at, qty if n.get("side") == "buy" else -qty))
        if o.get("order_class") != "mleg" and legs:
            _tagged_fill_events(legs, out)
    return out


def _broker_close_legs(o: dict) -> list[tuple[str, float, dict]]:
    """(unpadded symbol, signed filled qty, the leg) for each option leg of a broker
    close that filled on that contract's own expiration day (ET)."""
    legs = (o.get("legs") or []) if o.get("order_class") == "mleg" else [o, *(o.get("legs") or [])]
    out = []
    for leg in legs:
        sym = occ_unpadded(leg.get("symbol") or "")
        qty = _qty(leg.get("filled_qty"))
        m = _OCC.fullmatch(sym) if sym else None
        if not m or not isfinite(qty) or qty <= 0:
            continue
        if leg.get("asset_class") not in (None, "", "us_option"):
            continue
        yy, mm, dd = (int(g) for g in m.groups()[1:])
        try:
            expiry = date(2000 + yy, mm, dd)
        except ValueError:
            continue
        if _fill_date_et(leg.get("filled_at") or o.get("filled_at")) != expiry:
            continue
        out.append((sym, qty if leg.get("side") == "buy" else -qty, leg))
    return out


# The ledger is rebuilt from the full order history on every read (every /api call that
# needs positions), so a message about the same broker close would repeat each time and
# bury real errors. Each distinct message is logged once per process at its level, then
# at DEBUG.
_logged_once: set[tuple] = set()


def _log_once(level: int, key: tuple, msg: str, *args) -> None:
    if key in _logged_once:
        logger.debug(msg, *args)
        return
    _logged_once.add(key)
    logger.log(level, msg, *args)


def _broker_close_reductions(closes: list[dict], tagged_events: dict[str, list[tuple]],
                             retired: dict[tuple[str, str], float] | None = None
                             ) -> dict[str, float]:
    """Per symbol, the signed reduction Alpaca's expiration risk closes make to the app's
    own position (see ``_apply_broker_closes``). ``retired``, when given, collects the
    app quantity each close retired, keyed (broker order id, symbol)."""
    broker: dict[str, list[tuple]] = {}
    for o in closes:
        for sym, fill, leg in _broker_close_legs(o):
            broker.setdefault(sym, []).append(
                (_parse_ts(leg.get("filled_at") or o.get("filled_at")), fill, o.get("id")))
    out: dict[str, float] = {}
    for sym, legs in broker.items():
        tagged = tagged_events.get(sym, [])
        if any(at is None for at, _ in tagged):
            oids = [oid for _, _, oid in legs]
            _log_once(logging.WARNING, ("untimed", sym, tuple(oids)),
                      "Ledger: an app fill on %s has no fill time; Alpaca expiration "
                      "close(s) %s not applied (left for reconciliation)", sym, oids)
            continue
        events = sorted([(at, 0, q, None) for at, q in tagged] +
                        [(at, 1, q, oid) for at, q, oid in legs],
                        key=lambda e: (e[0], e[1]))   # same instant: the app's fill first
        pos = reduction = 0.0
        for _, kind, q, oid in events:
            if kind == 0:
                pos += q
            elif pos * q < 0:
                cut = min(abs(q), abs(pos)) * (1 if q > 0 else -1)
                pos += cut
                reduction += cut
                if retired is not None:
                    retired[(oid, sym)] = retired.get((oid, sym), 0.0) + abs(cut)
                _log_once(logging.INFO, ("retires", oid, sym, abs(cut)),
                          "Ledger: Alpaca expiration close %s retires %g of app-owned %s",
                          oid, abs(cut), sym)
        if reduction:
            out[sym] = reduction
    return out


def _apply_broker_closes(net: dict[str, float], closes: list[dict],
                         tagged_events: dict[str, list[tuple]]) -> None:
    """Reduce the app's own positions by Alpaca's expiration risk closes.

    Per symbol, the app's tagged fills and Alpaca's close legs are replayed in fill-time
    order. A broker leg is reduce-only and capped at the app's position AT THAT MOMENT:
    a buy only shrinks an app short toward 0, a sell only an app long; it never opens or
    flips one (the account is shared; the rest belongs to someone else), and a broker
    leg before the app's first fill is not ours. The replay's total reduction is added
    to the net, which already has confirmed expiry proofs applied (checked first against
    the tagged fills). A tagged fill with no fill time makes the order unknowable: that
    symbol's broker closes are not applied (the position stays visible to
    reconciliation)."""
    for sym, reduction in _broker_close_reductions(closes, tagged_events).items():
        # ``net`` already carries confirmed expiry proofs (checked against the tagged
        # fills alone). Evidence of both an expiry and a broker close for the same
        # contracts must never turn into a position the replay doesn't show.
        tagged = tagged_events.get(sym, [])
        tagged_sum = sum(q for _, q in tagged)
        replayed = tagged_sum + reduction
        result = net.get(sym, 0.0) + reduction
        if replayed * result < 0 or (replayed == 0 and result != 0):
            _log_once(logging.WARNING, ("overlap", sym, replayed, result),
                      "Ledger: expiry proof and Alpaca expiration close overlap on %s "
                      "(replayed %g, would be %g); holding it at 0", sym, replayed, result)
            result = 0.0
        net[sym] = result


async def broker_expiration_fills(symbols: set[str]) -> dict[str, dict]:
    """Alpaca's own expiration risk-close fills on these option symbols, per symbol:
    ``{"qty": signed contracts (buy +), "price": qty-weighted avg fill price,
    "filled_at": latest fill time, "order_ids": [...], "legs": [{"id": the leg's own
    order id (what a FILL activity names), "order_id": parent, "qty": signed}]}``. For booking a position the
    ledger shows closed by Alpaca (the fill prices are on its order). The quantities are
    the broker's whole fill on the shared account: cap them at the app's own position."""
    want = {occ_unpadded(s) for s in symbols}
    closes: list[dict] = []
    await app_orders("all", broker_closes=closes, copy=False)     # read-only walk
    out: dict[str, dict] = {}
    for o in closes:
        for sym, fill, leg in _broker_close_legs(o):
            if sym not in want:
                continue
            raw = leg.get("filled_avg_price")
            price = _qty(raw)
            if raw in (None, "") or not isfinite(price) or price <= 0:
                raise ValueError(f"broker close {o.get('id')} {sym} has no fill price")
            row = out.setdefault(sym, {"qty": 0.0, "notional": 0.0, "filled_at": "",
                                       "order_ids": [], "legs": []})
            if row["qty"] * fill < 0:
                raise ValueError(f"broker closes on {sym} both bought and sold; no single "
                                 f"fill price")
            row["qty"] += fill
            row["notional"] += abs(fill) * price
            row["filled_at"] = max(row["filled_at"], leg.get("filled_at") or o.get("filled_at") or "")
            row["order_ids"].append(o.get("id"))
            # A FILL activity names the leg's own order id, not the parent's.
            row["legs"].append({"id": leg.get("id") or o.get("id"), "order_id": o.get("id"),
                                "qty": int(round(fill))})
    return {sym: {"qty": int(round(r["qty"])),
                  "price": round(r["notional"] / abs(r["qty"]), 4) if r["qty"] else None,
                  # Unrounded sum of |qty| x price: lets a caller price one later sweep
                  # exactly from two running totals (qqq_credit_spread.sweeps).
                  "notional": r["notional"],
                  "filled_at": r["filled_at"], "order_ids": r["order_ids"],
                  "legs": r["legs"]}
            for sym, r in out.items()}


async def app_net_positions(*, include_expired: bool = False,
                            now: datetime | None = None,
                            apply_broker_closes: bool = True) -> dict[str, int]:
    """App-owned net quantity per symbol from its tagged order fills. Options past
    expiry are dropped unless ``include_expired`` (used to check a day's own fills
    after the close)."""
    net: dict[str, float] = {}
    broker_closes: list[dict] = []
    tagged = await app_orders("all", broker_closes=broker_closes, copy=False)  # read-only
    for o in tagged:
        _accumulate(o, net)
    if not include_expired:
        # A physical expiration has no sell/buy order. Consume only the shares and
        # option quantities assigned to a strategy by verified broker activities:
        # the in-app QQQ spread, and the removed SPY iron fly's kept history.
        days: dict[str, set[date]] = {"SPY": set(), "QQQ": set()}
        today = (now or _now()).astimezone(_ET).date()
        for symbol in net:
            if (m := _OCC.fullmatch(symbol)) and m.group(1) in days:
                yy, mm, dd = map(int, m.groups()[1:])
                expiry = date(2000 + yy, mm, dd)
                if expiry <= today:
                    days[m.group(1)].add(expiry)
        if days["SPY"]:
            # The removed SPY iron fly's frozen expiry proofs (ADR-0013): retired legs
            # and delivered shares, or past fills would show as live positions.
            from app.broker.legacy_spy import spy_expiry_adjustments
            _apply_expiry(net, "SPY", *await spy_expiry_adjustments(days["SPY"]))
        if days["QQQ"]:
            from app.strategies.qqq_credit_spread.store import expiry_adjustments
            ids = {str(o.get("id")) for o in tagged}
            for key in QQQ_RECORD_KEYS:           # they never share a contract (ADR-0032)
                _apply_expiry(net, "QQQ", *await expiry_adjustments(key, days["QQQ"], tagged_ids=ids))
    # apply_broker_closes=False: what the app's own fills leave held, before Alpaca's
    # expiration risk closes retire legs (the kill keeps those legs' records open for the
    # expiry reconciler, which books the liquidation from them).
    if broker_closes and apply_broker_closes:
        _apply_broker_closes(net, broker_closes, _tagged_fill_events(tagged))
    return {k: int(round(v)) for k, v in net.items()
            if int(round(v)) != 0 and (include_expired or not option_expired(k, now))}


async def broker_share_orders(after: datetime) -> list[dict]:
    """Untagged single-leg QQQ stock orders submitted after ``after``, as Alpaca returns
    them (id, side, qty, filled_qty, filled_avg_price, status, submitted_at, origin,
    broker_reason, ...): the evidence for booking Alpaca's own liquidation of a pin day's
    delivered shares (ADR-0022 section 8; ``qqq_credit_spread.expiry``). The app's tagged
    orders (the kill switch's sale) are left out: the ledger already nets those.
    Read-only; raises LedgerIncomplete on a partial history (callers fail closed)."""
    orders, _, _ = await _page_orders("all", account_symbol="QQQ", after=after.isoformat())
    return [o for o in orders
            if not is_app_owned(o.get("client_order_id")) and o.get("symbol") == "QQQ"
            and o.get("order_class") != "mleg"
            and (o.get("asset_class") or "us_equity") == "us_equity"]


async def account_positions() -> dict[str, dict]:
    rows = await request("GET", "/v2/positions") or []
    out: dict[str, dict] = {}
    for p in rows:
        symbol = occ_unpadded(p.get("symbol") or "")
        qty = int(_qty(p.get("qty")))
        if p.get("side") == "short":
            qty = -abs(qty)
        out[symbol] = {
            "qty": qty, "avg_entry_price": _qty(p.get("avg_entry_price")),
            "asset_class": p.get("asset_class") or ""}
    return out
