"""Order-execution latency measurements (ADR-0010 task 1): observe, never act.

Every order the app sends goes through ``orders._transmit`` after a durable
``record_intent``; every order read is a ``GET /v2/orders*`` through
``alpaca_client.request``. This module timestamps those points per order (keyed by the
client ref) and times every Alpaca HTTP request, so the stages of an order can be told
apart:

* ``request_to_submit_ms``: order-layer entry to the POST (ledger scan, quote reads,
  the intent row); local clock.
* ``post_ms``: the POST round trip; local clock.
* ``submit_to_broker_ms``: POST start to Alpaca's ``submitted_at``; mixes clocks.
* ``broker_fill_ms``: Alpaca's ``submitted_at`` to ``filled_at``; Alpaca's clock only.
* ``fill_to_observed_ms``: Alpaca's ``filled_at`` to the first local read that saw the
  final status; mixes clocks.
* ``request_to_observed_ms``: order-layer entry to that read; local clock.

Each order logs one ``ORDER_LATENCY {json}`` line when Alpaca acknowledges it and one
when a final status is first read. The last ``MAX_ORDERS`` records and per-endpoint
HTTP timings are kept in memory for ``GET /api/orders/latency`` (reset on restart).

Nothing here may raise into a caller or change what an order does: every hook is
wrapped, and records only ever read data the callers already have.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime, timezone

logger = logging.getLogger("trading.latency")

MAX_ORDERS = 500
HTTP_SAMPLES = 200
FINAL = {"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced"}
CONTEXT_FIELDS = ("limit", "mid_at_send", "natural_at_send", "legs", "attempt")
# legs: [{symbol, side ("buy"/"sell"), bid, ask, bid_size, ask_size}]

_requested: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "order_requested_at", default=None)
_decided: contextvars.ContextVar[tuple[float, str] | None] = contextvars.ContextVar(
    "order_decided_at", default=None)
_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "order_price_context", default=None)
# (wall time the POST returned, its round-trip ms), set by the HTTP client for the
# order POST running in this task; read by on_submit_done.
_last_post: contextvars.ContextVar[tuple[float, float] | None] = contextvars.ContextVar(
    "order_last_post", default=None)
_records: "OrderedDict[str, dict]" = OrderedDict()
_by_order_id: dict[str, str] = {}
_by_coid: dict[str, str] = {}
_http: dict[str, deque] = {}
_http_codes: dict[str, dict[str, int]] = {}      # path template -> {"429": n, "4xx": n, ...}
_started = datetime.now(timezone.utc)
_wall = time.time            # test hooks
_mono = time.monotonic


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def _parse(ts) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", ts)
    if not m:
        return None
    frac = f".{m.group(2)[:6]}" if m.group(2) else ""
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def _ms(a: float | None, b: float | None) -> float | None:
    return round((b - a) * 1000.0, 1) if a is not None and b is not None else None


# --- hooks (called by the order layer and the HTTP client) -------------------------
@contextmanager
def order_request():
    """Around an order API call (submit_combo_order / submit_option_order): marks when
    the order layer started on it, so the work before the POST is measured."""
    token = _requested.set(_wall())
    try:
        yield
    finally:
        _requested.reset(token)


def timed_request(fn):
    """Decorator form of ``order_request`` for the async order API functions."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        with order_request():
            return await fn(*args, **kwargs)
    return wrapper


@contextmanager
def decided(action_id: str, at: float | None = None):
    """For strategy runners: wrap the code that turns one decision into orders.
    ``action_id`` links every attempt of that action (e.g. "xsp_entry/2026-12-09"), so
    action fill time = last broker_filled_at - decided_at; ``at`` (epoch seconds)
    when the decision was made earlier than this call."""
    token = _decided.set((at if at is not None else _wall(), action_id))
    try:
        yield
    finally:
        _decided.reset(token)


@contextmanager
def order_context(**fields):
    """For callers that know the prices: ``limit``, ``mid_at_send``,
    ``natural_at_send``, ``attempt`` and ``legs`` ([{symbol, bid, ask, bid_size,
    ask_size}]), captured with the order sent inside the block."""
    token = _context.set({k: v for k, v in fields.items() if k in CONTEXT_FIELDS})
    try:
        yield
    finally:
        _context.reset(token)


def annotate(ref: str, **fields) -> None:
    """Add price context to an order already recorded (by its client ref)."""
    try:
        rec = _records.get(ref)
        if rec is not None:
            rec["context"].update({k: v for k, v in fields.items() if k in CONTEXT_FIELDS})
    except Exception:  # noqa: BLE001
        logger.debug("latency: annotate failed", exc_info=True)


def on_intent(ref: str, strategy: str, symbol: str, intent: str, qty: int) -> None:
    """The durable intent row was written (always before the POST)."""
    try:
        from app.broker.alpaca_client import tag
        now = _wall()
        dec = _decided.get()
        coid = tag(ref)
        _by_coid[coid] = ref
        _records[ref] = {
            "ref": ref, "_coid": coid, "order_id": None, "strategy": strategy or "", "symbol": symbol,
            "intent": intent, "qty": int(qty), "what": None,
            "decided_at": _iso(dec[0]) if dec else None, "action_id": dec[1] if dec else None,
            "context": dict(_context.get() or {}),
            "_requested": _requested.get() or now, "_submit": None, "_ack": None,
            "_observed": None, "_mono_submit": None,
            "broker_submitted_at": None, "broker_filled_at": None, "status": "submitting",
            "filled_qty": None, "reads": 0, "read_ms_total": 0.0, "list_reads": 0,
            "post_ms": None, "_stream_final": None, "stream_events": 0,
            "logged_final": False,
        }
        while len(_records) > MAX_ORDERS:
            # Finished orders go first, so a long-resting stop keeps its record.
            old_ref = next((r for r, v in _records.items() if v["logged_final"]),
                           next(iter(_records)))
            old = _records.pop(old_ref)
            if old.get("order_id"):
                _by_order_id.pop(old["order_id"], None)
            _by_coid.pop(old.get("_coid", ""), None)
    except Exception:  # noqa: BLE001 - measurement never affects an order
        logger.debug("latency: on_intent failed", exc_info=True)


def on_submit_start(ref: str, what: str) -> None:
    try:
        _last_post.set(None)
        rec = _records.get(ref)
        if rec is not None:
            rec["_submit"] = _wall()
            rec["_mono_submit"] = _mono()
            rec["what"] = what
    except Exception:  # noqa: BLE001
        logger.debug("latency: on_submit_start failed", exc_info=True)


def on_submit_done(ref: str, out: dict) -> None:
    """The POST returned (accepted, refused or unknown)."""
    try:
        rec = _records.get(ref)
        if rec is None or rec["_mono_submit"] is None:
            return
        post = _last_post.get()            # the POST's own round trip, if one was sent
        if post is not None:
            rec["_ack"], rec["post_ms"] = post[0], round(post[1], 1)
        oid = str(out.get("order_id") or "")
        if oid:
            rec["order_id"] = oid
            _by_order_id[oid] = ref
        if not rec["logged_final"]:        # a read may already have seen it finish
            rec["status"] = ("accepted" if out.get("transmitted") else
                             "unknown" if out.get("unknown_state") else
                             "refused" if post is not None else "not_sent")
        _log("submit", rec)
    except Exception:  # noqa: BLE001
        logger.debug("latency: on_submit_done failed", exc_info=True)


def on_http(method: str, path: str, ms: float, status: int | None) -> None:
    """Every Alpaca request, by method and path template."""
    try:
        key = f"{method.upper()} {_template(path)}"
        _http.setdefault(key, deque(maxlen=HTTP_SAMPLES)).append(ms)
        code = ("transport_error" if status is None else "429" if status == 429 else
                "4xx" if 400 <= status < 500 else "5xx" if status >= 500 else None)
        if code:
            counts = _http_codes.setdefault(key, {})
            counts[code] = counts.get(code, 0) + 1
        if method.upper() == "POST" and _template(path) == "/v2/orders":
            _last_post.set((_wall(), ms))
    except Exception:  # noqa: BLE001
        logger.debug("latency: on_http failed", exc_info=True)


def on_order_read(result, ms: float) -> None:
    """A successful GET /v2/orders* response: update every known order it contains.

    Counts are per order and stop once its final status was seen (a finished order
    keeps appearing in every ledger history page afterwards):
    ``reads``/``read_ms_total`` = single-order reads of it (GET /v2/orders/{id} or by
    client id) and their round trips; ``list_reads`` = listing pages that included
    it (a listing's time is shared by all its orders, so it isn't charged to any)."""
    try:
        listing = isinstance(result, list)
        orders = result if listing else [result] if isinstance(result, dict) else []
        for o in orders:
            if not isinstance(o, dict):
                continue
            ref = _by_order_id.get(str(o.get("id") or "")) or _ref_of(o)
            rec = _records.get(ref) if ref else None
            if rec is None or rec["logged_final"]:
                continue                   # unknown, or already finished: frozen
            if not rec["order_id"] and o.get("id"):
                rec["order_id"] = str(o["id"])
                _by_order_id[rec["order_id"]] = ref
            if listing:
                rec["list_reads"] += 1
            else:
                rec["reads"] += 1
                rec["read_ms_total"] = round(rec["read_ms_total"] + ms, 1)
            rec["broker_submitted_at"] = o.get("submitted_at") or rec["broker_submitted_at"]
            rec["broker_filled_at"] = o.get("filled_at") or rec["broker_filled_at"]
            rec["filled_qty"] = o.get("filled_qty", rec["filled_qty"])
            status = str(o.get("status") or "")
            if status:
                rec["status"] = status
            if status in FINAL and not rec["logged_final"]:
                rec["_observed"] = _wall()
                rec["logged_final"] = True
                _log("final", rec)
    except Exception:  # noqa: BLE001
        logger.debug("latency: on_order_read failed", exc_info=True)


def on_stream_event(order: dict, recv_wall: float) -> None:
    """ADR-0014 shadow: a trade_updates event for one of the app's orders. Records when
    the stream first delivered its final status, for comparison with the first REST
    read that saw it (``_observed``). Never changes the REST-derived fields."""
    try:
        ref = _by_order_id.get(str(order.get("id") or "")) or _ref_of(order)
        rec = _records.get(ref) if ref else None
        if rec is None:
            return
        rec["stream_events"] = rec.get("stream_events", 0) + 1
        if str(order.get("status") or "") in FINAL and rec.get("_stream_final") is None:
            rec["_stream_final"] = recv_wall
    except Exception:  # noqa: BLE001
        logger.debug("latency: on_stream_event failed", exc_info=True)


def _ref_of(o: dict) -> str | None:
    return _by_coid.get(str(o.get("client_order_id") or ""))


_ID = re.compile(r"/[0-9a-fA-F-]{16,}(?=/|$)")


def _template(path: str) -> str:
    return _ID.sub("/{id}", path.split("?")[0])


# --- views -------------------------------------------------------------------------
def view(rec: dict) -> dict:
    req, sub, ack, obs = rec["_requested"], rec["_submit"], rec["_ack"], rec["_observed"]
    bsub, bfill = _parse(rec["broker_submitted_at"]), _parse(rec["broker_filled_at"])
    dec = _parse(rec["decided_at"])
    return {
        "ref": rec["ref"], "order_id": rec["order_id"], "strategy": rec["strategy"],
        "symbol": rec["symbol"], "intent": rec["intent"], "what": rec["what"],
        "qty": rec["qty"], "status": rec["status"], "filled_qty": rec["filled_qty"],
        "action_id": rec["action_id"], "decided_at": rec["decided_at"],
        "context": rec["context"], "depth_short": _depth_short(rec),
        "requested_at": _iso(req), "submitted_at_local": _iso(sub),
        "acked_at_local": _iso(ack), "observed_at_local": _iso(obs),
        "broker_submitted_at": rec["broker_submitted_at"],
        "broker_filled_at": rec["broker_filled_at"],
        "reads": rec["reads"], "read_ms_total": rec["read_ms_total"],
        "list_reads": rec["list_reads"],
        "stream_events": rec.get("stream_events", 0),
        "stream_final_at_local": _iso(rec.get("_stream_final")),
        # local clock only: how much sooner the trade stream saw the final status than
        # the first REST read did (ADR-0014 shadow; positive = the stream was earlier)
        "stream_lead_ms": _ms(rec.get("_stream_final"), obs),
        "decision_to_request_ms": _ms(dec, req),
        "request_to_submit_ms": _ms(req, sub),
        "post_ms": rec["post_ms"],
        "request_to_observed_ms": _ms(req, obs),
        # mixed clocks (local vs Alpaca): subject to skew
        "submit_to_broker_ms": _ms(sub, bsub),
        "fill_to_observed_ms": _ms(bfill, obs),
        "fill_to_stream_ms": _ms(bfill, rec.get("_stream_final")),
        # Alpaca's clock only
        "broker_fill_ms": _ms(bsub, bfill),
    }


def _depth_short(rec: dict) -> list[str] | None:
    """Legs whose displayed size at the touch was below the order quantity: the ask
    size for a leg bought, the bid size for a leg sold (both when the side is not
    given). None when no leg context was recorded."""
    legs = (rec.get("context") or {}).get("legs")
    if not legs:
        return None
    short = []
    for leg in legs:
        try:
            side = str(leg.get("side") or "").lower()
            keys = ("ask_size",) if side == "buy" else ("bid_size",) if side == "sell" \
                else ("bid_size", "ask_size")
            if any(leg.get(k) is not None and float(leg[k]) < rec["qty"] for k in keys):
                short.append(str(leg.get("symbol")))
        except (TypeError, ValueError, AttributeError):
            continue
    return short


def _log(event: str, rec: dict) -> None:
    logger.info("ORDER_LATENCY %s", json.dumps({"event": event, **view(rec)},
                                               separators=(",", ":"), default=str))


_DERIVED = ("decision_to_request_ms", "request_to_submit_ms", "post_ms", "submit_to_broker_ms",
            "broker_fill_ms", "fill_to_observed_ms", "request_to_observed_ms",
            "fill_to_stream_ms", "stream_lead_ms")


def _stats(values: list[float]) -> dict:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"n": 0}

    def pct(p: float) -> float:
        return vals[min(len(vals) - 1, int(round(p * (len(vals) - 1))))]
    return {"n": len(vals), "p50": pct(0.5), "p95": pct(0.95), "max": vals[-1]}


def snapshot(limit: int = 50) -> dict:
    views = [view(r) for r in _records.values()]
    groups: dict[str, list[dict]] = {}
    for v in views:
        groups.setdefault(f"{v['strategy'] or '-'} {v['intent']}", []).append(v)
    return {
        "since": _started.isoformat(),
        "orders": list(reversed(views))[:max(0, int(limit))],
        "summary": {g: {f: _stats([v[f] for v in vs]) for f in _DERIVED}
                    for g, vs in sorted(groups.items())},
        "http": {k: {**_stats(list(d)), "errors": dict(_http_codes.get(k, {}))}
                 for k, d in sorted(_http.items())},
        "notes": ("_ms fields mixing the local clock and Alpaca's timestamps "
                  "(submit_to_broker_ms, fill_to_observed_ms) include any clock skew; "
                  "in memory only, reset on restart; ORDER_LATENCY log lines are durable."),
    }


def reset() -> None:
    """Tests only."""
    _records.clear()
    _by_order_id.clear()
    _by_coid.clear()
    _http.clear()
    _http_codes.clear()
