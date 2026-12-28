"""The in-app QQQ first-hour credit spread, one session at a time, on Alpaca PAPER.

Timeline (XNYS hours; half days shift the close to 12:50 / 12:55):
  10:30  entry      read the completed first hour, sell the $1 vertical at the mid,
                    re-price every 15 s, cancel if unfilled 10 min after 10:30
  15:50  flat exit  close the whole spread, walking the limit from mid to marketable,
                    aiming to be flat by 15:55 (the order is left working after that)
There is no model or intraday exit: every open spread is held to the 15:50 close.

Safety rules:
* the day's session row is written BEFORE any order (idempotent entry across restarts);
* every open/closed decision reads what the APP'S OWN tagged Alpaca orders filled, never
  what this process believes it sent;
* an action only fires inside its grace window; a late start records ``missed``;
* stopping the worker cancels its working order; positions are left to the operator
  (the kill switch flattens app-owned positions).
All collaborators are injected so the whole day runs in tests on simulated time.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import date, datetime, time, timedelta

import httpx

from app.broker import latency
from app.engine import entry_block
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.broker import (TERMINAL_UNFILLED, filled_qty,
                                                     leg_fill_prices, net_fill_price,
                                                     order_status)
from app.strategies.qqq_credit_spread.entry_gate import GO, NO, WAIT, EntryGate, Own, Said
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.sweeps import sweep_price

logger = logging.getLogger("trading.qqq_spread")

SLICE = 30.0                   # max single sleep, so stop/cancel lands promptly
ERROR_BACKOFF = 30.0
BAR_WAIT_STEP = 5.0
FUND_RETRY_STEP = 20.0         # seconds between fund-sizing retries inside the grace window
BAR_SETTLE = 15.0              # wait up to this long after 10:30 for the 10:30 bar
# Waits (s) between attempts to place an order that wasn't placed: a 429 or an unknown
# state (ADR-0010: back off; a 429 is never an order outcome).
SEND_BACKOFF = (1, 2, 4, 8, 15)
# The natural entry's stub guard re-reads the quotes this often (params.stub_*).
STUB_STEP = 1.0
# 10:29 priming: how long before the entry it starts, and the margin it must leave.
PRIME_LEAD = 60.0
PRIME_MARGIN = 2.0
# Entry orders whose state isn't known terminal (data.unsettled, "U"): re-checked at
# most this often on an open day (cancel by id/ref, fold a late fill), until 16:00.
U_RETRY = 30.0
# A close order whose state is unknown (data.close_unsettled, PR B): looked up again at
# most this often while it stays unknown (I10).
CLOSE_U_RETRY = 15.0
# An order whose reply was lost can land this many seconds after its request ended: only a lookup
# asked later than that and finding nothing means it never will.
LANDS_WITHIN = 20.0
LOOK_STEP = 1.0                 # until then it is looked up this often
PRICE_OLD = 5.0                 # s: an entry request leaves only at a price younger than this
SAVED_BEFORE = 10.0             # its saved time can be this much earlier than the request itself
# The strategies this holds for, tested for each: the 20 s and the saved time of the request (not a
# look for the order after it was given up). Any other sends no entry order (``do_entry``), and
# range-edge's switch reads this line.
LOST_ORDERS_FOR = ("qqq_credit_spread", "qqq_range_edge")
# A close just cancelled whose replacement was refused outright is resent at its old limit;
# that resend's own send loop rides out a 429 burst this long (C7) - never the work's
# polling window (the last resort keeps re-pricing with the takeable price).
FALLBACK_SEND_WINDOW = 30.0
def _keep_limit(limit: float):
    """A re-price callback that keeps one limit (a resend at the cancelled order's limit)."""
    async def keep(attempt: int):
        return round(float(limit), 2)
    return keep


class _DayLock:
    """Re-entrant for the task that holds it (a reconcile resolves, the resolver settles)."""

    def __init__(self) -> None:
        self._lock, self._owner, self._depth = asyncio.Lock(), None, 0

    def held_by_me(self) -> bool:
        return self._owner is not None and self._owner is asyncio.current_task()

    async def __aenter__(self):
        if self.held_by_me():
            self._depth += 1
            return self
        await self._lock.acquire()
        self._owner, self._depth = asyncio.current_task(), 1
        return self

    async def __aexit__(self, *exc) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


_close_u_locks: dict[tuple[int, str, date], _DayLock] = {}


def _close_u_lock(key: str, day: date) -> _DayLock:
    """One resolve/settle of a day's closes at a time in this process - the worker's paths
    (_close, the watcher, the last resort, the stale path), the kill reconcile and the
    after-close one-shot alike - so no two of them book from their own copies and lose an
    update (CODE REVIEWER on #188/#189)."""
    loop = id(asyncio.get_running_loop())   # an asyncio.Lock binds to one loop
    return _close_u_locks.setdefault((loop, key, day), _DayLock())


# What a close's booking writes: a copy read before another path booked must take these
# from the stored row (the lock serialises the bookings), and keep everything else it holds
# unsaved (e.g. data.last_resort, set just before _close runs).
_BOOKING_TOP = ("status", "reason", "realized_pnl")
_BOOKING_DATA = ("close_unsettled", "close_booked", "close_booked_px", "closes", "open_qty",
                 "exit_debit",
                 "leg_quantity", "fees", "fees_status", "close_u_alerted",
                 "close_u_after_alerted")


def _booked_map(data: dict) -> dict[str, int]:
    """data.close_booked: close order id -> the quantity of its fills booked (a list from an
    earlier version reads as fully booked)."""
    b = data.get("close_booked")
    if isinstance(b, list):
        b = data["close_booked"] = {str(i): 10**6 for i in b}
    return data.setdefault("close_booked", {}) if b is None else b


def _refresh_in_place(sess: dict, fresh: dict | None) -> None:
    """Take the booking fields of the stored session into the caller's copy, in place
    (the same ``data`` dict: callers hold ``data = sess["data"]``)."""
    if not fresh:
        return
    for k in _BOOKING_TOP:
        if k in fresh:
            sess[k] = fresh[k]
    data, stored = sess.setdefault("data", {}), fresh.get("data") or {}
    for k in _BOOKING_DATA:
        if k in stored:
            data[k] = stored[k]
        else:
            data.pop(k, None)


# ADR-0022 (hold to expiry): the watch-only pass starts this long before the bell (15:44,
# or 12:44 on a half day) - Alpaca's own liquidation of near-money 0DTE legs runs from
# about 15:45 and is booked as it happens.
WATCH_LEAD = timedelta(minutes=16)
# Without a 15:59 bar the 16:04 step retries the bar this long before it uses spot.
BAR_RETRY = timedelta(minutes=6)


_CLASSIFY_LOCKS: dict[int, asyncio.Lock] = {}


def _classify_lock() -> asyncio.Lock:
    """One lock per event loop (a module-level Lock would bind to the first loop)."""
    loop = asyncio.get_running_loop()
    return _CLASSIFY_LOCKS.setdefault(id(loop), asyncio.Lock())


class _RetryLater(Exception):
    """The 16:04 step can't decide yet (no 15:59 bar): retry quietly."""
HOLD_REASONS = {
    "otm": "held to expiry: both legs out of the money at the close - expected to expire "
           "worthless (provisional)",
    "itm": "held to expiry: both legs in the money at the close - max loss at expiry "
           "(provisional)",
    "pin": "held to expiry: pin - QQQ closed between or near the strikes; shares may be "
           "delivered tomorrow and need manual booking/attention",
    "unknown": "held to expiry: moneyness unknown (no close price) - treated as a pin; shares "
               "may be delivered tomorrow and need manual booking/attention",
    "one_leg": "short leg closed by Alpaca; long left to expire, booked by the reconciler",
    "one_leg_itm": "short leg closed by Alpaca; the long is in the money at the close and may "
                   "be exercised into shares - they need manual booking/attention",
}
TERMINAL = TERMINAL_UNFILLED | {"filled"}
# The worker loop's floor: no pass of run_forever is shorter than this, whatever path a
# step took (a path that forgets to wait can never spin: C9).
MIN_PASS = 1.0
# A close Alpaca accepted and then killed: treated like a rejection (backoff + cap).
REFUSED_AFTER_ACCEPT = ("order_rejected", "order_canceled", "order_expired")


def _stub_gap(price: dict, gap: float) -> bool:
    """The signal's natural more than ``gap`` below its mid (a stub quote?)."""
    natural, mid = price.get("natural"), price.get("mid")
    return natural is not None and mid is not None and natural < mid - gap - 1e-9


def _leg_book(quotes: dict, s: str, l: str) -> list[dict]:
    """Each leg's displayed top of book at this try, for the logs and the latency
    recorder (never used to decide): [{symbol, side, bid, ask, bid_size, ask_size}]."""
    out = []
    for sym, side in ((s, "sell"), (l, "buy")):
        q = quotes.get(sym) or {}
        out.append({"symbol": sym, "side": side, "bid": q.get("bid"), "ask": q.get("ask"),
                    "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size")})
    return out


def _pricing(v) -> tuple[float | None, dict]:
    """(limit, pricing info) from what a pricing callback returns: a limit, a pricing
    dict (limit, mid, concession, decided_at, ...) or None."""
    return (v.get("limit"), v) if isinstance(v, dict) else (v, {"limit": v})


HOLDING = ("entering", "open", "closing")
# First-hour bar problems that a later read can fix (wait until 15:00); any other
# signal outcome (a flat hour, a strike that can't be placed) still skips the day.
BAD_BARS = ("incomplete_first_hour", "missing_first_or_last_hour_minute", "invalid_first_hour")
# After 15:55 the watcher reads Alpaca every few seconds. A dropped connection or a
# timeout there is retried quietly with backoff; only a failure lasting longer than
# WATCH_ALERT_AFTER (or still failing at the bell) alerts. HTTP errors with a response
# (AlpacaError), an incomplete ledger and order/position errors are NOT transient.
TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
WATCH_BACKOFF = (5.0, 10.0, 20.0, 30.0)
WATCH_ALERT_AFTER = 180.0
# A rejected close is re-attempted at most CLOSE_MAX_REJECTS times, waiting
# CLOSE_REJECT_BACKOFF between tries (2026-12-03: an untagged external close made the
# watcher resubmit 267 rejected closes in 9.5 min and hit Alpaca 429s).
CLOSE_REJECT_BACKOFF = (15.0, 30.0, 60.0, 60.0)
CLOSE_MAX_REJECTS = 4
CLOSED_OUTSIDE = "closed outside the app"
# A spread knowingly held to expiry (both legs ITM, the $1.00-capped close can't fill):
# its own status, not "error"; the expiry reconciler books it the next morning.
EXPIRY_PENDING = "expiry_pending"
HELD_REASON = ("held to expiry at max loss: the spread is worth its full $1.00 width, so "
               "the capped close can't fill; awaiting broker exercise/assignment")
BROKER_LIQUIDATION = "closed by Alpaca expiration liquidation"
FLAT_CONFIRM_DELAY = 3.0       # a flat account must read flat twice, this far apart


class RealClock:
    def now(self) -> datetime:
        return datetime.now(L.ET)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

GATE_STEP = 1.0                 # seconds between two questions to the entry gate
GATE_LIMIT = 5.0                # an answer later than this counts as "wait"
GATE_LOOK = 0.25                # seconds between two looks for a Pause while it is asked
GATE_OLD = 2.0                  # an order leaves on a "go" younger than this, or it is asked again
GATE_BARS_AFTER = timedelta(minutes=1)      # after 10:30, before it works the first hour out itself
# How long a reason that asks for a person lasts before the alert, in seconds. Longer once it
# has an order: what Alpaca lists can lag behind that. Never at once: one failed read isn't news.
GATE_ALERT_BEFORE, GATE_ALERT_AFTER = 15.0, 180.0
GATE_ALERT_GAP = 30.0           # not heard for this long, or a "go" since: it begins anew

FUND_UNAVAILABLE = "fund snapshot unavailable: Alpaca equity not readable"


class QqqSpreadRunner:
    def __init__(self, key: str, params: QqqSpreadParams, feed, broker, clock, *,
                 store, alert_fn, log_fn,
                 entry_guard_fn=None, fund_fn=None, entries_paused_fn=None,
                 gate: EntryGate | None = None, name: str | None = None) -> None:
        self.key, self.p = key, params
        # A second QQQ spread (ADR-0032) asks its gate before it enters; ``name`` replaces
        # "QQQ" in its texts. Main has neither, and then nothing here differs.
        self.gate, self.name = gate, name
        self._cap_key = "qqq_credit_spread" if gate is None else key
        self._gate_day: tuple[L.SessionPlan, L.Signal, dict] | None = None
        self._gate_task: asyncio.Task | None = None      # a question not answered yet
        self._gate_ids: set[str] = set()                 # every entry order of the day
        self._gate_fills = 0                             # spreads the working entry has filled so far
        self._answer_at: datetime | None = None          # when the gate gave its last answer
        self._go_at: datetime | None = None              # its "go" that no order has used yet
        self._gate_alerts: dict[str, dict] = {}          # reason -> since when, last heard, sent
        # Pause/Stop with a session in flight (managed_exit): no NEW entry; the session
        # in flight is managed to its end. None = never paused (tests and replays).
        self.entries_paused_fn = entries_paused_fn
        self._manage_only = False
        self._u_next: dict[str, datetime] = {}           # day -> next U re-check (open)
        self._ended: dict[str, datetime] = {}            # ref -> when its last request ended
        self._posted: dict | None = None                 # the last entry request: ref, prices
        self._u_fail_since: dict[str, datetime] = {}     # day -> re-check failing since
        self._u_fail_alerted: set[str] = set()
        self._paused_cache: tuple[bool, datetime] | None = None
        self._pause_number = entry_block.number(key)
        self._pause_unread, self._pause_unread_day = False, None
        self._after_close_logged: dict[str, datetime] = {}
        self._close_u_fail_since: dict[str, datetime] = {}  # day -> close booking failing since
        self._close_u_fail_alerted: set[str] = set()
        self._stale_checked: date | None = None          # earlier days re-checked for
        self._stale_retry_at: datetime | None = None
        self._classify_fail_since: dict[str, datetime] = {}  # day -> first failed read
        self._one_shot = False                # classify_once: never sleep to retry
        self._retry_logged: tuple[str | None, datetime | None] = (None, None)
        # Daily fund snapshot sizing (date -> FundSizing | None). None keeps the fixed
        # max_contracts size (tests and replays).
        self.fund_fn = fund_fn
        self.entry_guard_fn = entry_guard_fn      # extra NEW-entry checks (daemon copy...)
        self.feed, self.broker, self.clock, self.store = feed, broker, clock, store
        self.alert_fn, self.log_fn = alert_fn, log_fn
        # Post-deadline watcher: the current Alpaca outage, if any (in memory only).
        self._watch_fail_since: datetime | None = None
        self._watch_fails = 0
        self._watch_alerted = False
        self._pin_alerted: set[tuple[str, str]] = set()   # (day, checkpoint) alerted
        self._primed_day: date | None = None              # 10:29 priming done for
        # Rejected close attempts for ONE session day (in memory): backoff and cap.
        # Reset when a new session day starts (the runner lives across days). Being
        # in memory, a worker or service restart also resets them: acceptable, a
        # restart is itself rate-limited and re-reads the account before any close.
        self._close_day: date | None = None
        self._close_rejects = 0
        self._close_retry_at: datetime | None = None
        self._close_cap_alerted = False
        # C7a/c: after a 429 the old-limit resend absorbed, re-pricing a resting close
        # (a cancel) waits until this time; never counted toward the cap.
        self._close_reprice_hold: datetime | None = None
        self._partial_alerted: set[str] = set()           # days alerted for a partial
        self._residual_alerted: set[str] = set()          # days alerted for a residual leg

    # ------------------------------------------------------------------ helpers
    def plan(self, d: date) -> L.SessionPlan | None:
        return L.session_plan(d, self.p.final_close_seconds, self.p.close_deadline_seconds)

    async def _log(self, msg: str, level: str = "info", category: str = "action",
                   data: dict | None = None) -> None:
        msg = self._named(msg)
        getattr(logger, "warning" if level in ("warning", "error") else "info")(msg)
        try:
            await self.log_fn(msg, level=level, category=category, strategy_key=self.key,
                              data=data)
        except Exception:  # noqa: BLE001 - journaling never breaks trading
            logger.exception("journal write failed")

    def _named(self, msg: str) -> str:
        """The strategy's own name in front, once there is more than one QQQ spread."""
        if self.name is None or msg.startswith(self.name):
            return msg
        return self.name + msg[3:] if msg.startswith("QQQ ") else f"{self.name}: {msg}"

    async def _alert(self, msg: str, data: dict | None = None, *, info: bool = False) -> None:
        msg = self._named(msg)
        await self._log(msg, level="info" if info else "error",
                        category="trade" if info else "system", data=data)
        try:
            await self.alert_fn("qqq_spread", msg, data or {})
        except Exception:  # noqa: BLE001
            logger.exception("alert failed")

    async def _sleep_until(self, target: datetime) -> None:
        while True:
            remaining = (target - self.clock.now()).total_seconds()
            if remaining <= 0:
                return
            await self.clock.sleep(min(SLICE, remaining))

    async def _finish(self, sess: dict, status: str, reason: str) -> None:
        sess["status"], sess["reason"] = status, reason
        await self.store.save(sess)
        await self._log(f"QQQ spread {sess['session_date']}: {status} - {reason}",
                        category="decision")

    @staticmethod
    def _syms(sess: dict) -> tuple[str, str]:
        sig = sess["data"]["signal"]
        return sig["short_symbol"], sig["long_symbol"]

    # ------------------------------------------------------------------ main loop
    async def _entries_paused(self, *, fresh: bool = False) -> bool:
        """Pause/Stop seen (no new entry). A failed read is "not paused" for this check
        (logged): a transient DB error must not abort an entry already in flight; the
        next check reads again (``_pause_read`` tells the two apart). Pause's block in memory
        counts at once, and so does any Pause since this worker began, also after a Start."""
        unread, self._pause_unread = self._pause_unread, False
        if entry_block.blocked(self.key) or entry_block.number(self.key) != self._pause_number:
            return True
        if self.entries_paused_fn is None:
            return False
        now = self.clock.now()
        cached = self._paused_cache
        if not fresh and cached is not None and 0 <= (now - cached[1]).total_seconds() < 1.0:
            return cached[0]          # at most one DB read a second (the entry chase polls)
        try:
            value = bool(await self.entries_paused_fn())
        except Exception:  # noqa: BLE001
            if not unread:                       # once, not every second
                logger.exception("QQQ entries-paused read failed; no new entry order until it works")
            self._pause_unread = True
            return False
        self._paused_cache = (value, now)
        return value

    async def _pause_read(self) -> bool | None:
        """Right before an entry order: paused, not paused, or None when it can't be read. None
        sends nothing and ends nothing: it is asked again until the entry deadline."""
        if self._manage_only or await self._entries_paused(fresh=True):
            return True
        if not self._pause_unread:
            return False
        day = self.clock.now().date()
        if self._pause_unread_day != day:                # one alert a day
            self._pause_unread_day = day
            await self._alert("QQQ entry waits: the app's database can't say whether QQQ is "
                              "paused. No entry order is sent until it can")
        return None

    async def run_forever(self, *, manage_only: bool = False) -> None:
        """The worker loop. ``manage_only`` (manage_existing) or a Pause/Stop seen while
        running: no new entry; the session in flight is managed to its end, then the
        loop returns."""
        await self._log(f"QQQ spread worker started ({self.broker.name})"
                        + (" - managing the session in flight only" if manage_only else ""))
        self._manage_only = manage_only
        started = False
        while True:
            try:
                if self._manage_only or await self._entries_paused():
                    self._manage_only = True
                    if (not await self.store.has_unfinished(self.key)
                            and not await self._u_pending()):
                        await self._log("QQQ spread worker finished the session in flight; "
                                        "stopping (entries paused)")
                        return
                if not started:
                    await self.startup()
                    started = True
                before = self.clock.now()
                await self.step()
                elapsed = (self.clock.now() - before).total_seconds()
                if elapsed < MIN_PASS:                  # (a clock step back: just MIN_PASS)
                    await self.clock.sleep(min(MIN_PASS, MIN_PASS - elapsed))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad step must not end the day
                logger.exception("QQQ spread step failed")
                await self._alert(f"QQQ spread step failed: {type(exc).__name__}: {exc}")
                await self.clock.sleep(ERROR_BACKOFF)

    async def _u_pending(self) -> bool:
        """Today's day still has an entry order in U before its after-close check: the
        worker keeps re-checking it (E16, I7), even once the day is closed."""
        now = self.clock.now()
        plan = self.plan(now.date())
        if plan is None:
            return False
        sess = await self.store.get_session(self.key, plan.day)
        data = (sess or {}).get("data") or {}
        if data.get("close_unsettled") and not data.get("close_u_after_alerted"):
            return True            # U includes the close side: a close still unresolved
        return bool(self._entry_pending(sess)
                    and not data.get("u_close_alerted")
                    and now < plan.close + timedelta(minutes=6))   # the after-close check ran

    async def startup(self) -> None:
        """Resolve days left holding by an earlier run before acting on today."""
        today = self.clock.now().date()
        for old in await self.store.unresolved_before(self.key, today):
            await self._resolve_stale(old)
        self._stale_checked = today
        sess = await self.store.get_session(self.key, today)
        if sess and sess["status"] == "entering":
            plan = self.plan(today)
            if plan is not None:
                await self._u_recheck(sess, plan)        # quiet through an outage (I10)
            else:
                await self._reconcile_entry(sess)

    async def step(self) -> None:
        now = self.clock.now()
        if self._stale_checked != now.date() and (self._stale_retry_at is None
                                                  or now >= self._stale_retry_at):
            # Once per calendar day, not only at startup: an earlier day still marked
            # holding or entering (e.g. an after-close check that kept failing past
            # midnight) is settled by the next morning, never left behind.
            self._stale_checked = now.date()
            try:
                for old in await self.store.unresolved_before(self.key, now.date()):
                    await self._resolve_stale(old)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retried at the next day's first step
                logger.exception("QQQ earlier-day re-check failed")
                self._stale_checked = None                 # retried in a few minutes
                self._stale_retry_at = now + timedelta(minutes=5)
        plan = self.plan(now.date())
        if plan is not None and plan.day != self._close_day:
            self._new_close_day(plan.day)
            today = await self.store.get_session(self.key, plan.day)
            if today and (today.get("data") or {}).get("close_abandoned"):
                # C7d across a restart: the day was abandoned at the cap (alerted, its
                # kept close named) - a restarted worker never re-prices or re-alerts it.
                self._close_rejects, self._close_cap_alerted = CLOSE_MAX_REJECTS, True
        if plan is None or now >= plan.close + timedelta(minutes=5):
            if await self._after_close(plan) is False:
                return            # its entry check failed: retried after a back-off
            if not self._manage_only:
                await self._sleep_until(self._next_morning(now))
            return
        sess = await self.store.get_session(self.key, plan.day)
        status = sess["status"] if sess else "pending"
        self._share_entry_ids(sess)
        if status == "entering":
            # An entry order whose state isn't settled (a lost reply, an unconfirmed
            # cancel), or a step that failed after the row was written: reconcile from
            # the ledger and the unsettled orders - never re-enter. Quiet through an
            # Alpaca outage (I10): retried with a back-off, one alert after 3 min.
            if not await self._u_recheck(sess, plan):
                await self.clock.sleep(self.p.reprice_seconds)
            return
        if status == "pending":
            if self._manage_only or await self._entries_paused():
                # Pause/Stop: never a new entry. A wait saved before the pause (no order
                # sent) is closed as skipped, so a later Start never resumes it and
                # enters late. run_forever returns here (nothing in flight); a bare
                # step loop (tests) rests to the end of the day.
                if sess and sess["data"].get("entry_waiting") and not sess["data"].get("entry_order"):
                    await self._finish(sess, "skipped", "strategy paused during the entry "
                                                        "wait (no order was sent)")
                if not self._manage_only:
                    await self._sleep_until(plan.close + timedelta(minutes=5))
                return
            if now < plan.entry:
                prime_at = plan.entry - timedelta(seconds=PRIME_LEAD)
                if now < prime_at:
                    await self._sleep_until(prime_at)
                    return
                if self._primed_day != plan.day:
                    self._primed_day = plan.day
                    if self.gate is None:        # else no price is read before it may start
                        await self._prime(plan)
                await self._sleep_until(plan.entry)
                return
            await self.do_entry(plan, sess)
            return
        if self._entry_pending(sess) and now < plan.close:
            # E16 (entry side): an entry order still unsettled on an open or later day.
            # Re-check it (cancel by id/ref, fold a late fill) at most every U_RETRY s,
            # until 16:00. Never touches a close order.
            if now >= self._u_next.get(str(plan.day), now) or now >= plan.final_close:
                # From 15:50, on every pass before the close path runs (I7): cancel-confirm
                # the entry orders and fold their fills, so a close books what it sends
                # and an entry order's fill is never taken for a close fill.
                self._u_next[str(plan.day)] = now + timedelta(seconds=U_RETRY)
                await self._u_recheck(sess, plan)
            status = sess["status"]
        if status not in HOLDING:
            if not self._manage_only:
                await self._sleep_until(min(plan.close + timedelta(minutes=5),
                                            now + timedelta(seconds=U_RETRY))
                                        if self._entry_pending(sess)
                                        else plan.close + timedelta(minutes=5))   # day done
            return
        data = sess["data"]
        if self.p.hold_to_expiry:
            # ADR-0022: no close order, ever. Hold to the watch-only pass (15:44), then
            # watch to 16:04 and classify the day.
            watch_from = plan.close - WATCH_LEAD
            if now < watch_from:
                await self._sleep_until(min(watch_from, self._u_next.get(str(plan.day), now))
                                        if self._entry_pending(sess) else watch_from)
                return
            await self._watch_hold(plan, sess)
            return
        if now < plan.final_close:                   # hold to the 15:50 flat exit
            if self._entry_pending(sess):            # wake for the next U re-check
                await self._sleep_until(min(plan.final_close,
                                            self._u_next.get(str(plan.day), now)))
                return
            await self._sleep_until(plan.final_close)
            return
        blocked = data.get("close_blocked")
        if (isinstance(blocked, dict) and str(blocked.get("id")) in self._entry_ids(sess)
                and not any(str(m.get("id")) == str(blocked.get("id"))
                            for m in data.get("unsettled") or [])):
            # An entry order the entry side has already settled (and folded): it is no
            # close - drop the block so _close never re-reads it as one.
            data.pop("close_blocked", None)
            await self.store.save(sess)
            blocked = None
        if isinstance(blocked, dict) and str(blocked.get("id")) in self._entry_ids(sess):
            # main's _close is blocked by an ENTRY order (C11, the I7 exception). The
            # entry side owns it: the close path must not run until the entry re-check
            # has settled it (a fill landing between the two would read as a close
            # fill). Pin alerts and the 16:04 check still run.
            if now >= plan.close + timedelta(minutes=4):
                await self._after_close(plan)
                return
            await self._check_pin_risk(plan, sess, now)
            await self.clock.sleep(self.p.reprice_seconds)
            return
        if not (data.get("final_close") or {}).get("done"):
            await self.do_final_close(plan, sess)    # retried after an error until it ran
            return
        await self._watch_after_deadline(plan, sess)

    def _new_close_day(self, day: date) -> None:
        """A new session day: yesterday's rejected-close backoff and cap don't carry."""
        self._close_day = day
        self._close_rejects, self._close_retry_at, self._close_cap_alerted = 0, None, False
        self._close_reprice_hold = None

    async def _account_legs(self, s: str, l: str) -> tuple[int, int] | None:
        """The account's (short, long) in these legs, or None when it can't be read.
        A failed read must never block a close: the caller falls back to the ledger,
        and Alpaca's explicit *_to_close intents already refuse anything that would
        open a position."""
        try:
            return await self.broker.account_leg_quantities(s, l)
        except Exception as exc:  # noqa: BLE001 - fall back to the ledger, never block
            await self._log(f"QQQ account positions unreadable ({type(exc).__name__}: "
                            f"{exc}); using the app's own orders for the close",
                            level="warning")
            return None

    def _next_morning(self, now: datetime) -> datetime:
        return datetime.combine(now.date() + timedelta(days=1), time(9, 0), tzinfo=L.ET)

    # ------------------------------------------------------------------ entry
    def entry_block(self) -> str | None:
        if (errs := self.p.validate()):
            return "invalid settings: " + "; ".join(errs)
        if (why := self.broker.routing_block()) is not None:
            return why
        if self.entry_guard_fn is not None and (why := self.entry_guard_fn()) is not None:
            return why
        from app.broker.account_mode import entries_block_reason
        if (why := entries_block_reason()):     # live: the morning check failed - today's
            return why                           # entry only; the worker keeps running
        return None

    async def _prime(self, plan: L.SessionPlan) -> None:
        """10:29 (user-approved speed-up): load the expiry's chain and subscribe the
        candidate strikes' quotes on both sides, so the 10:30 decision reads them from
        the cache. Best effort and bounded to end before 10:30: a failure, a missing
        spot or a timeout only logs, and 10:30 loads and subscribes as it always did.
        Changes nothing about the signal, the bar gate, prices or orders."""
        prime = getattr(self.feed, "prime", None)
        if prime is None:
            return
        budget = (plan.entry - self.clock.now()).total_seconds() - PRIME_MARGIN
        if budget <= 0:
            return
        try:
            async def run() -> tuple[float | None, int]:
                spot = await self.feed.spot()
                return spot, (0 if spot is None else await prime(plan.day, spot))
            spot, n = await asyncio.wait_for(run(), timeout=budget)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - priming is never allowed to block
            await self._log(f"QQQ 10:29 priming skipped ({type(exc).__name__}); the "
                            f"10:30 entry loads quotes as usual", level="warning")
            return
        if spot is None:
            await self._log("QQQ 10:29 priming skipped (no fresh QQQ price); the 10:30 "
                            "entry loads quotes as usual", level="warning")
            return
        await self._log(f"QQQ primed {n} option quotes around {spot:.2f} for the "
                        f"10:30 entry", level="info")

    async def do_entry(self, plan: L.SessionPlan, sess: dict | None) -> None:
        sess = (sess or await self.store.create_session(self.key, plan.day)
                or await self.store.get_session(self.key, plan.day))
        if sess["status"] != "pending":
            return
        from app.broker import account_mode     # the account this day trades on (kept)
        sess.setdefault("data", {}).setdefault("account", account_mode.mode())
        now = self.clock.now()
        # A day that began waiting for clean data in time (data.entry_waiting, saved when
        # a wait starts) resumes the wait after a restart: the late-start rule is about
        # the runner itself starting late, not about a data wait.
        waiting = bool((sess.get("data") or {}).get("entry_waiting"))
        if not waiting and not L.within_grace(plan.entry, now, self.p.grace_minutes):
            late = (now - plan.entry).total_seconds() / 60
            await self._finish(sess, "missed",
                               f"started {late:.0f} min after the {plan.entry:%H:%M} entry; "
                               f"a late entry no longer matches its signal")
            return
        if (why := self.entry_block()) is not None:
            await self._finish(sess, "skipped", why)
            return
        data = sess["data"]
        min_rule_fund = None           # the fund when the snapshot sized 1 by the minimum rule
        if self.fund_fn is not None:
            # Live: the snapshot position, no max_contracts cap.
            deadline = plan.entry + timedelta(minutes=self.p.grace_minutes)
            if waiting:       # a resumed wait: retry the fund read for a grace from now
                deadline = max(deadline, now + timedelta(minutes=self.p.grace_minutes))
            f = await self.fund_fn(plan.day)
            retried = False
            while f is None and self.clock.now() + timedelta(seconds=FUND_RETRY_STEP) < deadline:
                await self.clock.sleep(FUND_RETRY_STEP)     # retry within the entry grace window
                f = await self.fund_fn(plan.day)
                retried = True
            if f is not None:
                # The read itself can be slow: never send an order at the edge of the window
                # (a resumed data wait has its own 15:00 edge guard below).
                if not waiting and self.clock.now() >= deadline - timedelta(
                        seconds=self.p.reprice_seconds):
                    await self._finish(sess, "skipped",
                                       "entry window closed while waiting for the fund snapshot")
                    return
                if retried and (why := self.entry_block()) is not None:
                    await self._finish(sess, "skipped", why)
                    return
            if f is None:
                alert = not data.get("fund_alerted")    # one alert per day
                data["fund_alerted"] = True
                await self._finish(sess, "skipped", FUND_UNAVAILABLE)
                if alert:
                    await self._alert(f"QQQ spread skipped: {FUND_UNAVAILABLE}")
                return
            data["fund"] = {"snapshot_date": f.snapshot_date.isoformat(), "equity": f.equity,
                            "percent": f.percent, "fund": f.fund, "position": f.position}
            qty = int(f.position)
            if qty < 1:
                await self._finish(sess, "skipped",
                                   f"fund too small: ${f.fund:,.2f} < ${f.per_unit:,.0f}")
                return
            if 0 < float(f.fund) < float(f.per_unit):
                min_rule_fund = float(f.fund)   # checked against the max loss at entry
        else:
            from app.broker.account_mode import is_live
            if is_live():
                # ADR-0025: live sizes only from the fund snapshot, so a large dashboard
                # cap can never size from max_contracts (tests and replays only).
                logger.error("QQQ live entry without fund sizing refused (fixed size)")
                await self._finish(sess, "skipped", "live mode sizes only from the fund "
                                                    "snapshot (no fixed size)")
                return
            # Fixed size: every trade is max_contracts spreads.
            qty = int(self.p.max_contracts)
            data.update(max_contracts=self.p.max_contracts)
            if qty < 1:
                await self._finish(sess, "skipped", "max_contracts is 0 (QQQ_SPREAD_MAX_CONTRACTS)")
                return
        from app.broker.account_mode import capped, note_entry_sized
        sized, qty = qty, capped(self._cap_key, qty)   # the live cap, whatever sized it
        if self.fund_fn is not None and not self.p.hold_to_expiry and qty > 1:
            # The 15:50 close can misprice or strand part of several spreads ("Known gaps",
            # docs/qqq-close-hardening-table.md): with hold off, the day trades one.
            why = (f"hold to expiry is off (QQQ_SPREAD_HOLD_TO_EXPIRY): trading 1 QQQ spread "
                   f"instead of {qty}, as the 15:50 close is not safe with several")
            qty = data["hold_off_size"] = 1
            await self._alert(why)
        if waiting and data.get("sized_qty") is not None:
            # A resumed data wait (after a restart) never trades more than it first sized:
            # a cap raised meanwhile applies from the next entry, as the dashboard said.
            qty = min(qty, int(data["sized_qty"]))
        data["sized_qty"] = qty                              # saved with the wait
        note_entry_sized(self._cap_key, plan.day)      # a later cap change: next entry
        if qty < sized:
            await self._log(f"QQQ size capped: {sized} -> {qty} spread(s) "
                            f"(QQQ_SPREAD_MAX_SPREADS)", category="signal")
        if qty < 1:
            await self._finish(sess, "skipped", "the strategy's cap is 0 (QQQ_SPREAD_MAX_SPREADS)")
            return
        deadline = plan.entry + timedelta(minutes=self.p.grace_minutes)
        if self.gate is None:
            bars = await self._first_hour_bars(plan, deadline)
            signal, reason = L.first_hour_signal(bars, plan)
        else:
            signal, qty, reason = *await self._gate_strikes(plan, sess, qty), None
            if signal is None:
                return                                       # the day has ended
        # Never skip a day for bad data, never trade on it (the user, 2026-12-15: "Wait
        # until 15:00", "Wait until cutoff", "Keep waiting, never skip"). Bad first-hour
        # bars are re-fetched (every BAR_WAIT_STEP: each fetch is a candle snapshot) until
        # the 9:30-10:29 hour is usable, then the normal signal runs on it. A flat hour
        # still skips. No order is ever sent within reprice_seconds of the entry deadline
        # (15:00, or a half day's final close): still waiting then -> the day is unfilled.
        entry_deadline = self._entry_deadline(plan)
        last_send = entry_deadline - timedelta(seconds=self.p.reprice_seconds)
        bars_since = None
        while signal is None and reason in BAD_BARS:
            now = self.clock.now()
            if bars_since is None:
                bars_since = now
                await self._log(f"QQQ entry: first-hour bars not usable yet ({reason}); "
                                f"re-checking, no order sent", level="warning")
                await self._mark_waiting(sess, "bars", reason)
            if now + timedelta(seconds=BAR_WAIT_STEP) >= last_send:
                data["entry_bars_wait"] = {"seconds": (now - bars_since).total_seconds(),
                                           "reason": reason, "cleared": False}
                await self._unfilled(sess, f"first-hour bars still not usable at "
                                           f"{entry_deadline:%H:%M}: {reason}")
                return
            await self.clock.sleep(BAR_WAIT_STEP)
            bars = await self._first_hour_bars(plan, self.clock.now())
            signal, reason = L.first_hour_signal(bars, plan)
        if bars_since is not None:
            data["entry_bars_wait"] = {
                "seconds": (self.clock.now() - bars_since).total_seconds(),
                "reason": "cleared" if signal is not None else reason,
                "cleared": signal is not None}
        if signal is None:
            await self._finish(sess, "skipped", f"no_trade:{reason}")
            return
        s, l = signal.short_symbol, signal.long_symbol
        data.update(signal=signal.to_dict(), quantity=qty)
        await self._shares_held_alert(sess)            # §9: alert only, never a skip
        # The first order is priced only off a CLEAN read: every leg has a fresh valid
        # quote (the feed drops stale, one-sided and crossed ones), the mid credit is
        # positive and >= min_credit, a natural exists and (natural entry) it is not a
        # stub - within stub_gap of the mid (the 10:30 stub guard). Otherwise re-read
        # every second with no order. The deadline is checked after every read, so a
        # slow read that ends past the edge never sends.
        gap = self.p.stub_gap
        bad_since, last_why, reasons, logged = None, None, [], set()
        while True:
            quotes = await self.feed.option_quotes([s, l], plan.day)
            credit, reason = L.spread_limit_credit(quotes, s, l)
            first = self._entry_price(quotes, s, l, 0) if credit is not None else None
            kind, why = "data", None
            if credit is None or first is None:
                why = reason or "missing_option_quote"   # no natural: a bid/ask missing
            elif credit < self.p.min_credit:
                why = f"credit_below_min ({credit:.4f} < {self.p.min_credit:.2f})"
            elif self.p.entry_price == "natural" and _stub_gap(first, gap):
                kind = "stub"
                why = f"stub (natural {first['natural']:.2f} vs mid {first['mid']:.3f})"
            now = self.clock.now()
            if why is None and now < last_send:
                if self.gate is None:
                    break
                if (asked := await self._gate_wait(plan, sess, self._may_send(sess, qty))) is None:
                    return                                   # the day has ended
                if not asked[1] and self.clock.now() < last_send:
                    break
                continue                                     # it waited: read the prices again
            if why is not None:
                last_why = why
                if why.split(" ")[0] not in reasons:
                    reasons.append(why.split(" ")[0])
                if bad_since is None:
                    bad_since = now
                    await self._mark_waiting(sess, kind, why)
                waited = (now - bad_since).total_seconds()
                # A brief stub (under stub_wait_seconds) is routine: warn only if it lasts.
                if kind not in logged and (kind == "data" or waited >= self.p.stub_wait_seconds):
                    logged.add(kind)
                    await self._log(f"QQQ entry: no clean quote at the signal ({why}); "
                                    f"re-checking every second, no order sent",
                                    level="warning")
            if now + timedelta(seconds=STUB_STEP) >= last_send or now >= last_send:
                data.update(entry_quotes=quotes, entry_quote_wait={
                    "seconds": (now - (bad_since or now)).total_seconds(),
                    "reasons": reasons, "last": last_why or "deadline", "cleared": False})
                await self._unfilled(sess, f"no clean quote from the signal to "
                                           f"{entry_deadline:%H:%M}: "
                                           f"{last_why or ('resumed after the entry deadline' if waiting else 'the entry window closed')}")
                return
            await self.clock.sleep(STUB_STEP)
        if bad_since is not None:
            data["entry_quote_wait"] = {
                "seconds": (self.clock.now() - bad_since).total_seconds(),
                "reasons": reasons, "last": last_why, "cleared": True}
        data["entry_quotes"] = quotes
        if ((bars_since or bad_since or self.gate) is not None
                and (why := self.entry_block()) is not None):
            await self._finish(sess, "skipped", why)   # a guard that changed during the wait
            return
        first = self._improve_first(first)
        credit = first["limit"]
        # limit_credit is the booked credit when a fill has no price (or after a restart
        # mid-entry): the NATURAL, never the improved first price, so it can only
        # understate. The improved price is in the tries and data.entry_improvement.
        data.update(observed_credit=round(first["mid"], 4),
                    limit_credit=first.get("natural_limit", credit),
                    natural_credit=first.get("natural"), entry_price=self.p.entry_price,
                    decided_at=first["decided_at"])
        if min_rule_fund is not None:
            # The minimum rule (1 spread below one $1,000 unit) trades only when the fund
            # covers one spread's WORST-CASE max loss (the PM, for the user, 12-23): at the
            # lowest credit the entry walk may accept (min_credit, never at the first
            # order's credit - a later try can fill lower), plus the fees of opening and
            # closing it: (width - min_credit) x 100 + 4 fills' fees (~$98.16).
            max_loss = round((L.WIDTH - float(self.p.min_credit)) * 100
                             + 4 * float(self.p.fees_per_contract), 2)
            data["min_rule"] = {"fund": min_rule_fund, "max_loss": max_loss,
                                "min_credit": round(float(self.p.min_credit), 2),
                                "first_credit": round(float(credit), 2)}
            if min_rule_fund < max_loss:
                why = (f"fund too small to cover one spread's max loss "
                       f"(${min_rule_fund:,.2f} < ${max_loss:,.2f})")
                await self._finish(sess, "skipped", why)    # journals the skip and why
                return
        # No floor at the signal's natural (the user, 2026-12-15: "i don't want to skip
        # any day"): every try sells at the fresh natural, never below min_credit. Fills
        # below the signal's natural are accepted.
        since = self.clock.now()
        paused = await self._pause_read()
        if paused is False and self._gate_old(since):
            await self._mark_waiting(sess, "pause", "reading Pause took too long")
            return                       # the next step decides again, and asks the gate again
        if paused is None:
            await self._mark_waiting(sess, "pause", "Pause can't be read")
            while await self._pause_read() is None:
                if self.clock.now() + timedelta(seconds=STUB_STEP) >= last_send:
                    await self._unfilled(sess, f"Pause can't be read at {entry_deadline:%H:%M}")
                    return
                await self.clock.sleep(STUB_STEP)
            return                       # the next step decides again, on fresh bars and quotes
        if paused:
            await self._finish(sess, "skipped", "strategy paused before the entry "
                                                "(no order was sent)")
            return
        from app.broker.account_mode import entries_block_reason
        if (block := entries_block_reason()):    # set while this entry was being decided
            await self._finish(sess, "skipped", f"{block} (no order was sent)")
            return
        if self.key not in LOST_ORDERS_FOR:
            why = "this version can lose an entry order of this strategy when Alpaca's reply is lost"
            await self._finish(sess, "skipped", f"{why} (no order was sent)")
            await self._alert(f"QQQ entry: no order today: {why}")
            return
        sess["status"] = "entering"
        data["unsettled"] = []
        await self.store.save(sess)              # durable BEFORE the order
        side = "put" if signal.right == "P" else "call"
        await self._log(f"QQQ entry: sell {qty} {side} spread {s}/{l} @ {credit:.2f} credit "
                        f"({_acct()})", category="signal", data=signal.to_dict())

        async def reprice(attempt: int):
            q = await self.feed.option_quotes([s, l], plan.day)
            fresh = self._entry_price(q, s, l, attempt)
            if (self.p.entry_price == "natural" and fresh is not None
                    and _stub_gap(fresh, self.p.stub_gap)):
                # The 10:30 stub check on every later try: a book that looks stubbed
                # (natural more than stub_gap below the mid) never sets the price. The
                # resting order stays as it is and the next read decides; no skip.
                await self._note_entry_stub(data, fresh)
                return None
            data.pop("entry_stub_active", None)
            return fresh

        # The same quantity as sized at 10:30 until filled or 15:00 (the user: "keep
        # trying to fill at mid prices every sec at same quantity"; a higher max loss
        # on a late, smaller credit is an accepted risk, ADR-0010).
        decided = datetime.fromisoformat(first["decided_at"]).timestamp()
        with latency.decided(f"qqq_entry/{plan.day.isoformat()}", at=decided):
            work = await self._work_order(s, l, qty, first, True, self._entry_deadline(plan),
                                          reprice, cancel_at_deadline=True,
                                          track=lambda m: self._track(sess, m))
        data["entry_order"] = work
        # _work_order confirmed every order it sent terminal, except the one it hands
        # back unsettled (an unconfirmed cancel, or a ref whose state is unknown).
        sent_at = next((m["sent_at"] for m in data.get("unsettled") or [] if m.get("sent_at")
                        and m.get("ref") == work.get("unresolved_ref")), None)
        data["unsettled"] = ([{"id": work.get("working_order_id"),
                               "ref": work.get("unresolved_ref"), "side": "entry",
                               "state": work.get("detail") or work.get("status"),
                               **({"sent_at": sent_at} if sent_at else {})}]
                             if work.get("working_order_id") or work.get("unresolved_ref")
                             else [])
        await self._note_improvement(data, first, work, qty)
        if data["unsettled"]:
            await self.store.save(sess)
            m = data["unsettled"][0]
            which = m["id"] or f"with client ref {m['ref']}"
            what = "state UNKNOWN" if not m["id"] else "cancel NOT confirmed"
            data["u_alerted"] = True
            await self._alert(f"QQQ entry order {which} {what} ({work.get('detail')}): it "
                              f"may still fill; the worker keeps cancelling it and manages "
                              f"what the account holds")
            await self._reconcile_entry(sess, plan)
            return
        await self._settle_entry(sess, work)
        if work.get("status") in ("rejected", "rejected_on_reprice", "order_rejected"):
            held = sess["status"] == "open"             # it may be closed again already
            done = max(int(work.get("filled") or 0),    # it landed right then
                       int(data.get("open_qty") or 0) if held else 0)
            # Words only: Alpaca's text can carry amounts or ids of the account.
            why = re.sub(r"\S*\d\S*", "…", str(work.get("detail") or "no reason given"))
            await self._alert(f"QQQ entry order refused: {why}. "
                              + (f"{done} of {qty} spread(s) filled{' and are held' if held else ''}; "
                                 f"the rest is not tried again today" if done else
                                 "The entry is not tried again today, but an order that Alpaca never "
                                 "confirmed may still fill" if data.get("lost") else
                                 "No spread was opened and the entry is not tried again today"))

    # ------------------------------------------------ the entry gate (a second QQQ spread)
    async def _ask(self, question, *, queue: bool = True):
        """The gate's answer, or None: none in time, or a Pause came first. A late one is left
        to finish, never cancelled (it may be reading from the shared quote stream), and
        nothing else is asked until it has. ``queue`` False: then don't wait for it either."""
        old = self._gate_task
        if old is not None and not old.done() and not (queue and await self._answered(old)):
            return None

        async def timed():
            answer = await question()
            self._answer_at = self.clock.now()
            return answer
        task = self._gate_task = asyncio.ensure_future(timed())
        if not await self._answered(task):
            return None
        if task.cancelled() or task.exception() is not None:
            logger.warning("%s: the entry gate failed", self.name or self.key,
                           exc_info=None if task.cancelled() else task.exception())
            return None
        return task.result()

    async def _answered(self, task: asyncio.Task) -> bool:
        """Wait for it, but not past GATE_LIMIT and never past a Pause."""
        for _ in range(max(1, round(GATE_LIMIT / GATE_LOOK))):
            await asyncio.wait({task}, timeout=GATE_LOOK)
            if task.done():
                return True
            if self._manage_only or await self._entries_paused(fresh=True):
                return False
        return False

    @staticmethod
    def _said(said: Said | None) -> Said:
        if said is None:
            return Said(WAIT, "no answer yet from the check before the entry")
        return said if said.decision in (GO, NO) else Said(WAIT, said.reason, said.alert)

    async def _gate_wait(self, plan: L.SessionPlan, sess: dict, question):
        """Ask until the answer is "go": (the value that came with it, whether it waited).
        None: the day has ended, for "no", a Pause, or a "wait" at the last entry time.
        ``question()`` returns (Said, value), or None."""
        last_send = self._entry_deadline(plan) - timedelta(seconds=self.p.reprice_seconds)
        waited, told = False, None
        while True:
            answer = await self._ask(question)
            said, value = (self._said(answer and answer[0]), answer and answer[1])
            if said.decision == GO and self.clock.now() < last_send:
                self._gone()
                return value, waited
            if self._manage_only or await self._entries_paused():
                await self._finish(sess, "skipped", "strategy paused before the entry "
                                                    "(no order was sent)")
                return None
            if said.decision == NO:
                await self._finish(sess, "skipped", said.reason)
                if said.alert:
                    await self._alert(f"QQQ entry: {said.reason}")
                return None
            why = said.reason if said.decision == WAIT else "the entry window closed"
            if self.clock.now() + timedelta(seconds=GATE_STEP) >= last_send:
                await self._finish(sess, "skipped", f"No entry today: {why}")
                await self._alert(f"QQQ entry: no entry today: {why}")
                return None
            waited = True
            await self._mark_waiting(sess, "gate", why)
            if why != told:
                told = why
                await self._log(f"QQQ entry waits: {why}")
            await self._gate_alert(said)
            await self.clock.sleep(GATE_STEP)

    async def _gate_strikes(self, plan: L.SessionPlan, sess: dict,
                            qty: int) -> tuple[L.Signal | None, int]:
        """This spread's own strikes, and how many of ``qty`` the limit for both leaves.
        (None, 0): the day has ended."""
        async def signal():
            chosen = await self.gate.signal(
                plan, lambda: self._settled_first_hour(plan))
            if chosen.said.decision == GO and chosen.signal is None:
                return Said(WAIT, "the strikes are not known yet"), None
            return chosen.said, chosen

        async def room():
            n, why = await self.gate.room(plan, qty)
            return Said(WAIT if n is None else GO, why), (n, why)
        if (got := await self._gate_wait(plan, sess, signal)) is None:
            return None, 0
        chosen = got[0]
        if (got := await self._gate_wait(plan, sess, room)) is None:
            return None, 0
        (n, why), data = got[0], sess["data"]
        if (left := min(qty, max(0, int(n)))) < 1:
            await self._finish(sess, "skipped", why)         # can be every day: no alert
            return None, 0
        if left < qty:
            await self._log(f"QQQ size limited: {qty} -> {left} spread(s): {why}",
                            category="signal")
        data.update(sized_qty=left, moved_by=chosen.moved_by)
        self._gate_day = (plan, chosen.signal, sess)
        self._gate_ids, self._gate_alerts, self._gate_fills = set(), {}, 0
        return chosen.signal, left

    @staticmethod
    def _ids_of(m: dict) -> set[str]:
        """An order's id at Alpaca and our tagged client id for it, as far as known."""
        from app.broker import alpaca_client as ac
        return ({str(m["id"])} if m.get("id") else set()) | ({ac.tag(m["ref"])} if m.get("ref") else set())

    def _own(self, sess: dict) -> Own:
        """This day's entry orders, replaced and cancelled ones too (Alpaca can still list one
        as working for a moment), and every fill known so far."""
        data = sess["data"]
        s, l = self._syms(sess)
        n = self._gate_fills + sum(int(f["n"]) for f in data.get("entry_late_fills") or [])
        known = [self._ids_of(m) for m in data.get("unsettled") or []]
        return Own(frozenset(self._gate_ids.union(self._entry_ids(sess), *known)),
                   {s: -n, l: n} if n else {})

    async def _gate_alert(self, said: Said) -> None:
        """Alert once for a reason that asks for a person, when it has lasted."""
        if not said.alert:
            return
        now, a = self.clock.now(), self._gate_alerts.get(said.reason)
        if a is None or (now - a["heard"]).total_seconds() >= GATE_ALERT_GAP:
            a = self._gate_alerts[said.reason] = {"since": now, "sent": False}
        a["heard"] = now
        lasts = GATE_ALERT_AFTER if self._gate_ids else GATE_ALERT_BEFORE
        if not a["sent"] and (now - a["since"]).total_seconds() >= lasts:
            a["sent"] = True
            await self._alert(f"QQQ entry waits: {said.reason}")

    def _gate_old(self, since: datetime) -> bool:
        """Reading Pause took so long that the gate's answer from before it no longer counts."""
        return (self.gate is not None
                and (self.clock.now() - since).total_seconds() >= GATE_OLD)

    def _may_send(self, sess: dict, qty: int):
        plan, signal, _ = self._gate_day

        async def ask():
            return await self.gate.may_send(plan, signal, qty, self._own(sess)), None
        return ask

    async def _gate_replace(self, remaining: int, old: float, new: float) -> bool:
        plan, signal, _ = self._gate_day
        more = round(max(0.0, (old - new) * 100 * remaining), 2)

        async def ask():
            return await self.gate.may_replace(plan, signal, remaining, more)
        said = self._said(await self._ask(ask, queue=False))
        if said.decision != GO:
            await self._gate_alert(said)
            return False
        self._gone()
        return True

    def _gone(self) -> None:
        """The gate said "go": what it had to wait for is over."""
        self._go_at = self._answer_at
        self._gate_alerts.clear()

    async def _gate_ready(self, ref: str | None, unsent: str | None, qty: int, price: float,
                          info: dict, deadline: datetime, track, reprice, *, new_price=False):
        """Right before an entry order leaves: time left, a price and a "go" that aren't old, and
        no Pause since. (what ``_send`` returns, or None to go on; the price; its info).
        ``ref``: an earlier order whose reply was lost. ``unsent``: this one's, saved already.
        ``new_price``: never at the price it has, however young."""
        over, rounds, since = None, 0, None if new_price else self.clock.now()
        if since is not None and info.get("decided_at"):
            since = datetime.fromisoformat(info["decided_at"])
        while over is None:
            now, rounds = self.clock.now(), rounds + 1
            if now >= deadline:
                if rounds > 4:
                    await self._alert("QQQ entry: no order went out in time; the price, Pause or "
                                      "the checks before it couldn't be read")
                over = await self._resolve_opening_ref(
                    ref, {"transmitted": False, "too_late": True,
                          "detail": "the entry window closed"}, price, info, track=track)
            elif since is None or (now - since).total_seconds() >= PRICE_OLD:
                new, new_info = _pricing(await reprice())
                if new is not None:
                    price, info, since = new, new_info, self.clock.now()
                elif (over := await self._meanwhile(ref, price, info, track)) is None:
                    await self.clock.sleep(STUB_STEP)      # never at the old price: read it again
            elif self._go_at is not None and (now - self._go_at).total_seconds() < GATE_OLD:
                return None, price, info
            else:
                over = await self._gate_resend(ref, qty, price, info, deadline, track)
                paused = await self._pause_read() if over is None else False
                if paused:
                    over = await self._resolve_opening_ref(
                        ref, {"transmitted": False, "paused": True,
                              "detail": "entries paused by Pause/Stop"}, price, info, track=track)
                elif paused is None:
                    self._go_at = None
                    await self.clock.sleep(STUB_STEP)
        if unsent is not None:
            await track({"ref": unsent, "gone": True})
        return over, price, info

    async def _meanwhile(self, ref: str | None, price: float, info: dict, track) -> tuple | None:
        """While an order has to wait: what ``_send`` returns when a lost one has landed or a
        Pause has come, else None. The order just found is handed on, never asked for again."""
        if (found := await self._arrived(ref)) is not None:
            return found
        if self._manage_only or await self._entries_paused(fresh=True):
            return await self._resolve_opening_ref(
                ref, {"transmitted": False, "paused": True,
                      "detail": "entries paused by Pause/Stop"}, price, info, track=track)
        return None

    async def _gate_resend(self, ref: str | None, qty: int, price: float, info: dict,
                           deadline: datetime, track) -> tuple | None:
        """May the next order go out? None: yes; else what ``_send`` returns. While it waits, a
        lost order is looked up, so one that landed is never left resting unnoticed. "Not there"
        proves nothing yet: the same ref goes out again, which Alpaca refuses if it did land."""
        ask, told = self._may_send(self._gate_day[2], qty), None
        while True:
            answer = await self._ask(ask)
            said = self._said(answer and answer[0])
            if said.decision == GO:
                self._gone()
                return None
            if (over := await self._meanwhile(ref, price, info, track)) is not None:
                return over
            late = self.clock.now() + timedelta(seconds=GATE_STEP) >= deadline
            if late or said.decision == NO:
                over = await self._resolve_opening_ref(
                    ref, {"transmitted": False, "gate": True, "detail": said.reason}, price, info,
                    track=track)
                if (said.decision == WAIT or said.alert) and not over[0].get("transmitted"):
                    await self._alert(f"QQQ entry: no further order today: {said.reason}")
                return over
            if said.reason != told:
                told = said.reason
                await self._log(f"QQQ entry waits before another order: {told}")
            await self._gate_alert(said)
            await self.clock.sleep(GATE_STEP)

    def _older(self, at: datetime, seconds: float) -> bool:
        return (self.clock.now() - at).total_seconds() >= seconds

    def _improve_first(self, first: dict) -> dict:
        """The first entry order's price improvement (params.improve_cents): the natural
        plus that many cents, capped at the highest cent strictly below the mid, used only
        when that is above the natural. Later tries price at the fresh natural, so the
        first replace (after min_replace_seconds) is the plain natural rule."""
        k = int(self.p.improve_cents)
        natural = first["limit"]
        if self.p.entry_price != "natural" or k <= 0 or first.get("mid") is None:
            return first
        below_mid = math.ceil(round(float(first["mid"]) * 100, 6)) / 100 - 0.01
        improved = round(min(natural + 0.01 * k, below_mid), 2)
        if improved <= natural + 1e-9:
            return {**first, "improvement": 0.0}
        return {**first, "limit": improved, "improvement": round(improved - natural, 2),
                "natural_limit": natural}

    async def _note_improvement(self, data: dict, first: dict, work: dict, qty: int) -> None:
        """Per day: was the first-order improvement attempted, did it fill in its window
        (on that first order, before any replace), and the fill vs the natural limit at
        the signal (per spread and in dollars for the filled quantity)."""
        if self.p.entry_price != "natural":
            return
        natural = first.get("natural_limit", first["limit"])
        # What was actually TRANSMITTED first (a refused first submit is re-priced to the
        # fresh natural by _send): never the intended price.
        tries = work.get("tries") or []
        sent = tries[0].get("limit") if tries else None
        attempted = sent is not None and sent > natural + 1e-9
        fill, filled = work.get("fill_price"), int(work.get("filled") or 0)
        in_window = attempted and work.get("status") == "filled" and len(work.get("order_ids") or []) == 1
        age = None
        if in_window and tries[0].get("submitted_at"):
            age = round((self.clock.now()
                         - datetime.fromisoformat(tries[0]["submitted_at"])).total_seconds(), 1)
        vs = round(fill - natural, 4) if fill is not None else None
        data["entry_improvement"] = {
            "attempted": attempted, "cents": int(self.p.improve_cents),
            "limit": sent, "natural": natural, "mid": first.get("mid"),
            "filled_in_window": in_window, "first_order_age_s": age, "fill": fill,
            "vs_natural": vs, "vs_natural_dollars": (round(vs * 100 * filled, 2)
                                                     if vs is not None else None)}
        if attempted:
            await self._log(f"QQQ entry improvement: first order at {sent:.2f} vs "
                            f"natural {natural:.2f} (mid {first['mid']:.3f}); "
                            f"{'filled in the window' if in_window else 'not filled in the window'}"
                            + (f"; fill {fill:.2f} = {vs:+.2f} vs the natural" if vs is not None
                               else ""), category="trade")

    async def _mark_waiting(self, sess: dict, kind: str, why: str) -> None:
        """Persist that the day is waiting for clean data (once), so a restart resumes
        the wait instead of treating the day as a late start."""
        if sess["data"].get("entry_waiting"):
            return
        sess["data"]["entry_waiting"] = {"since": self.clock.now().isoformat(),
                                         "kind": kind, "why": why}
        await self.store.save(sess)

    async def _unfilled(self, sess: dict, detail: str) -> None:
        """The entry deadline came while waiting for clean data: no order was ever
        sent; the day ends unfilled (one alert)."""
        await self._finish(sess, "skipped", f"entry_unfilled ({detail}; no order was sent)")
        await self._alert(f"QQQ entry unfilled: {detail} - no order was sent")

    async def _note_entry_stub(self, data: dict, fresh: dict) -> None:
        """Record a mid-entry stub hold (count, first and last time) and log the start of
        each stubbed stretch once, not every second."""
        now = self.clock.now().isoformat()
        holds = data.setdefault("entry_stub_holds", {"count": 0, "first_at": now})
        holds.update(count=holds["count"] + 1, last_at=now)
        if not data.get("entry_stub_active"):
            data["entry_stub_active"] = True
            await self._log(f"QQQ entry: the book looks stubbed (natural "
                            f"{fresh['natural']:.2f} vs mid {fresh['mid']:.3f}); the resting "
                            f"order is kept and the quotes re-read", level="warning")

    async def _first_hour_bars(self, plan: L.SessionPlan, deadline: datetime) -> list[dict]:
        """Bars through the 10:29 minute; wait briefly for the last one to arrive."""
        last_needed = int((plan.entry - timedelta(minutes=1)).timestamp() * 1000)
        after = int(plan.entry.timestamp() * 1000)
        bars: list[dict] = []
        while True:
            bars = await self.feed.minute_bars(plan.open, plan.entry + timedelta(minutes=1)) or []
            have_last = any(int(b["time"]) >= last_needed for b in bars)
            # The 10:29 close sets colour and strike: only trust it once the 10:30 bar
            # has started (or a short settle time has passed).
            settled = (any(int(b["time"]) >= after for b in bars)
                       or self.clock.now() >= plan.entry + timedelta(seconds=BAR_SETTLE))
            if have_last and settled:
                return [b for b in bars if int(b["time"]) < after]
            if self.clock.now() + timedelta(seconds=BAR_WAIT_STEP) >= deadline:
                return bars
            await self.clock.sleep(BAR_WAIT_STEP)

    async def _settled_first_hour(self, plan: L.SessionPlan) -> list[dict]:
        """One read of the first hour, for the gate, which asks again. Empty until 10:31: its last
        close can still change in the first seconds after the hour, and with it the side."""
        if self.clock.now() < plan.entry + GATE_BARS_AFTER:
            return []
        after = int(plan.entry.timestamp() * 1000)
        bars = await self.feed.minute_bars(plan.open, plan.entry + timedelta(minutes=1)) or []
        return [b for b in bars if int(b["time"]) < after]

    async def _settle_entry(self, sess: dict, work: dict) -> None:
        data = sess["data"]
        s, l = self._syms(sess)
        sq, lq = await self.broker.leg_quantities(s, l)
        qty = min(sq, lq)
        if sq != lq:
            await self._alert(f"QQQ entry left unmatched legs: short {sq}, long {lq} "
                              f"(" + _acct() + ") - check the account", {"short": sq, "long": lq})
        if qty < 1:
            if self._ever_filled(data, work) or sq or lq:
                # Traded, now flat (the kill switch, Alpaca's liquidation): never a
                # quiet skip (R11).
                await self._traded_flat(sess, s, l, work)
                return
            detail = work.get("detail") or ""
            await self._finish(sess, "skipped", f"entry_unfilled ({work.get('status')}"
                                                f"{': ' + detail if detail else ''})")
            return
        await self._open_position(sess, work, qty)

    async def _open_position(self, sess: dict, work: dict, qty: int) -> None:
        """Book ``qty`` spreads open at the work's fill prices (the limit stands in when
        Alpaca gave none)."""
        data = sess["data"]
        s, l = self._syms(sess)
        legs = work.get("leg_prices") or {}
        net = work.get("fill_price")
        if net is None:
            net = data.get("limit_credit")
        short_px = legs.get(s, net)
        long_px = legs.get(l, 0.0 if s not in legs else max(0.0, legs[s] - net))
        now, plan = self.clock.now(), self.plan(sess["session_date"])
        if plan is not None and now.date() != plan.day:
            now = plan.entry           # an earlier day's entry (R12): never dated today
        # Fill accounting for later passes (E14, I8): how many known fills this booking
        # accounts for, and the spreads booked WITHOUT their own fill price (a lot at
        # ``net``), re-priced once their fills are read.
        priced = int(work.get("priced", work.get("filled") if work.get("fill_price")
                                is not None else 0) or 0)
        known = int(work.get("filled") or 0)
        data["entry_fills_booked"] = known
        data["entry_unpriced"] = ([{"n": qty - min(qty, priced), "net": round(net, 4),
                                    "sell": round(short_px, 4), "buy": round(long_px, 4)}]
                                  if qty > priced else [])
        data["entry_used"] = {f["id"]: {k: f.get(k) for k in ("n", "px", "legs")}
                              for f in data.get("entry_late_fills") or []}
        data.update(entry_quantity=qty, open_qty=qty, filled_credit=round(net, 4),
                    # "limit" when Alpaca gave no fill price and the limit stands in.
                    filled_credit_source="fill" if work.get("fill_price") is not None
                    else "limit",
                    entry_time=now.isoformat())
        self._book_fill_fees(data, qty)
        sess["status"], sess["reason"] = "open", f"sold {qty} @ {net:.2f} credit"
        if not await self.store.open_legs_and_save(sess, s, l, qty, short_px, long_px, now):
            return
        if known > qty:
            await self._alert(f"QQQ entry: {known} spread(s) filled but the account holds "
                              f"{qty} - the other {known - qty} were closed outside the "
                              f"runner; their P&L is not booked - check the account")
        await self._log(f"QQQ entry FILLED: {qty} x {s}/{l} @ {net:.2f} credit ({_acct()})",
                        category="trade", data={"order": work})

    # ------------------------------------------------------------------ entry recovery
    # Two state variables (ARCHITECT's state machine, #154-core): ``held`` = the app
    # ledger's quantity (read before any decision, I2) and ``U`` = data.unsettled, the
    # entry orders sent whose state isn't known terminal. An order leaves U only on a
    # confirmed terminal status or a confirmed "missing" lookup (I1).
    @staticmethod
    def _unsettled(sess: dict | None) -> list[dict]:
        return list(((sess or {}).get("data") or {}).get("unsettled") or [])

    def _entry_pending(self, sess: dict | None) -> bool:
        """Entry work left on a day: an order in U, or fills read but not yet folded
        into the position (a fold a failed ledger read interrupted - I2, E14)."""
        if not sess:
            return False
        return bool(self._unsettled(sess)) or (
            sess["status"] != "entering" and bool(self._new_tranches(sess["data"])))

    @staticmethod
    def _u_names(sess: dict) -> str:
        return ", ".join(m.get("id") or f"ref {m.get('ref')}"
                         for m in sess["data"].get("unsettled") or [])

    def _share_entry_ids(self, sess: dict | None) -> None:
        """Tell the broker which open-order ids are this day's ENTRY orders (in U, or
        recorded by the entry), so its listing marks them opening whatever Alpaca's
        response shape - the close path never books an entry fill as a close fill."""
        if not hasattr(self.broker, "entry_ids"):
            return
        from app.broker import alpaca_client as ac
        self.broker.entry_ids = self._entry_ids(sess)
        # A lost-reply entry whose id isn't known yet: matched by its client_order_id.
        self.broker.entry_coids = {ac.tag(m["ref"]) for m in
                                   ((sess or {}).get("data") or {}).get("unsettled") or []
                                   if m.get("ref")}

    @staticmethod
    def _entry_ids(sess: dict | None) -> set[str]:
        """This day's ENTRY order ids: in U, recorded by the entry, or read as fills."""
        data = (sess or {}).get("data") or {}
        ids = {str(m["id"]) for m in data.get("unsettled") or [] if m.get("id")}
        ids |= {str(i) for i in (data.get("entry_order") or {}).get("order_ids") or []}
        ids |= {str(f["id"]) for f in data.get("entry_late_fills") or []}
        return ids

    async def _track(self, sess: dict, m: dict) -> None:
        """Persist an entry order the moment it may exist (a transmitted id, or a ref
        whose reply was lost), so a kill or crash mid-send never loses it (P5)."""
        u = sess["data"].setdefault("unsettled", [])
        ref = m.get("ref")
        if self.gate is not None:
            self._gate_ids |= self._ids_of(m)
        hit = next((x for x in u if (m.get("id") and x.get("id") == m.get("id"))
                    or (ref and x.get("ref") == ref)), None)
        given_up = False
        if m.get("gone"):
            if hit is not None:
                u.remove(hit)
            given_up = bool(m.get("lost")) and self._give_up(sess, ref)
        elif hit is not None:
            hit.update({k: v for k, v in m.items() if v is not None})
        else:
            u.append({"id": m.get("id"), "ref": ref, "side": "entry", "state": m.get("state"),
                      **({"sent_at": m["sent_at"]} if m.get("sent_at") else {})})
        await self.store.save(sess)
        self._share_entry_ids(sess)
        if given_up:
            await self._given_up_alert(sess, ref)

    @staticmethod
    def _ever_filled(data: dict, work: dict | None = None) -> bool:
        return bool((work or {}).get("filled") or (data.get("entry_order") or {}).get("filled")
                    or data.get("entry_late_fills") or data.get("entry_ever_held"))

    @staticmethod
    def _entry_work(data: dict, status: str, detail: str) -> dict:
        """The entry's fills so far - the entry order's own record plus every fill read
        from an unsettled order since - as one work dict, so a settle books the fills
        at their OWN prices (I8), not at the limit."""
        parts = []
        eo = data.get("entry_order") or {}
        if eo.get("filled"):
            parts.append((int(eo["filled"]), eo.get("fill_price"), eo.get("leg_prices") or {}))
        for f in data.get("entry_late_fills") or []:
            parts.append((int(f["n"]), f.get("px"), f.get("legs") or {}))
        priced = [(n, px) for n, px, _ in parts if px is not None]
        out = {"status": status, "detail": detail, "filled": sum(n for n, _, _ in parts),
               "priced": sum(n for n, _ in priced), "fill_price": None, "leg_prices": {}}
        if priced:
            out["fill_price"] = round(sum(n * px for n, px in priced)
                                      / sum(n for n, _ in priced), 4)
        num: dict[str, float] = {}
        den: dict[str, int] = {}
        for n, _, lp in parts:
            for sym, px in lp.items():
                num[sym] = num.get(sym, 0.0) + n * px
                den[sym] = den.get(sym, 0) + n
        out["leg_prices"] = {sym: round(num[sym] / den[sym], 4) for sym in num}
        return out

    def _over(self, day: date, at: datetime) -> bool:
        """The day's options no longer trade: what isn't there then never comes."""
        plan = self.plan(day)
        return plan is not None and at >= plan.close

    def _may_land(self, m: dict, asked: datetime, day: date) -> bool:
        """An order that wasn't there when ``asked`` may still land: that was too soon after its
        last request. Without a saved time (an older day) it counts from the first look. After
        the day's close nothing lands any more."""
        if self._over(day, asked):
            return False
        at, within = self._ended.get(m["ref"]), LANDS_WITHIN
        if at is None:
            at = datetime.fromisoformat(m.setdefault("sent_at", asked.isoformat()))
            within += SAVED_BEFORE
        return (asked - at).total_seconds() < within

    async def _look_up(self, ref: str) -> tuple[str, dict | None]:
        """``broker.order_by_ref``, but "missing" is only said once the order can't land any
        more; until then it is looked up again and again."""
        while True:
            asked = self.clock.now()             # it can land while the answer is on its way
            state, o = await self.broker.order_by_ref(ref)
            if state != "missing" or ref not in self._ended or not self._may_land(
                    {"ref": ref}, asked, asked.astimezone(L.ET).date()):
                return state, o
            await self.clock.sleep(LOOK_STEP)

    @staticmethod
    def _give_up(sess: dict, ref: str) -> bool:
        """Remember an entry order given up as "never landed", for Pause's answer: it may still
        fill. This worker does nothing more about it. True when it is new: once it is saved, the
        caller alerts (``_given_up_alert``), so a later start doesn't say it again."""
        lost = sess["data"].setdefault("lost", [])
        if any(m["ref"] == ref for m in lost):
            return False
        lost.append({"ref": ref})
        return True

    async def _given_up_alert(self, sess: dict, ref: str) -> None:
        sig = sess["data"].get("signal") or {}   # its strikes: two QQQ spreads can be there
        strikes = "/".join(f"{x:g}" for x in (sig.get("short_strike"), sig.get("long_strike")) if x)
        side = {"P": " put", "C": " call"}.get(sig.get("right"), "")
        await self._alert(f"Alpaca never confirmed the QQQ entry order ({strikes}{side} spread, "
                          f"ref {ref}); it may still fill. "
                          f"Check Alpaca for an open order or a spread")

    async def _found_alert(self, oid: str) -> None:
        await self._alert(f"QQQ entry order {oid}: Alpaca's reply was lost, but the order arrived; "
                          f"the app works with it", info=True)

    async def _settle_unsettled(self, sess: dict, *, adopt: bool) -> None:
        """Refresh U from the open-orders listing (a ref matched by its tagged
        client_order_id; on an entering day any listed order on these legs is the
        entry's), then cancel-confirm every member: terminal -> out of U, its fills
        kept; a ref looked up first (missing -> out; error -> stays). Saved."""
        from app.broker import alpaca_client as ac
        data = sess["data"]
        s, l = self._syms(sess)
        u = data.setdefault("unsettled", [])
        eo = data.get("entry_order") or {}
        for key in ("working_order_id", "unresolved_ref"):        # rows saved before U
            v = eo.get(key)
            if v and not any(m.get("id" if key == "working_order_id" else "ref") == v
                             for m in u):
                u.append({"id": v if key == "working_order_id" else None,
                          "ref": v if key == "unresolved_ref" else None,
                          "side": "entry", "state": eo.get("status")})
        for o in await self.broker.working_orders({s, l}):
            oid, coid = str(o.get("id")), o.get("client_order_id")
            hit = next((m for m in u if m.get("id") == oid
                        or (m.get("ref") and coid == ac.tag(m["ref"]))), None)
            if hit is not None:
                if not hit.get("id"):
                    await self._found_alert(oid)
                hit.update(id=oid, state="resting")
            elif adopt:
                u.append({"id": oid, "ref": None, "side": "entry", "state": "resting"})
        fills = data.setdefault("entry_late_fills", [])

        def seen(o: dict | None, oid: str) -> None:
            """Keep the latest fill read of each order (cumulative), whatever its
            state, so a settle books it at its own prices (I8)."""
            n = filled_qty(o)
            f = next((x for x in fills if x["id"] == oid), None)
            if n > 0 and (f is None or n > f["n"]):
                if f is None:
                    fills.append(f := {"id": oid})
                f.update(n=n, px=net_fill_price(o, True), legs=leg_fill_prices(o))
        given_up = []
        for m in list(u):
            if not m.get("id"):
                asked = self.clock.now()         # it can land while the answer is on its way
                state, o = await self.broker.order_by_ref(m["ref"])
                if state == "missing":
                    if self._may_land(m, asked, sess["session_date"]):
                        m["state"] = "may_land"
                    else:
                        u.remove(m)              # confirmed: it never landed
                        if (not self._over(sess["session_date"], asked)
                                and self._give_up(sess, m["ref"])):
                            given_up.append(m["ref"])
                    continue
                if state != "found" or not (o or {}).get("id"):
                    m["state"] = "unknown"       # error: stays in U (I1)
                    continue
                m["id"] = str(o["id"])
                await self._found_alert(m["id"])
            final = await self.broker.cancel_confirmed(m["id"])
            seen(final, m["id"])
            if final is None or order_status(final) not in TERMINAL:
                m["state"] = "cancel_unconfirmed"
                continue
            u.remove(m)
            blocked = data.get("close_blocked")
            if isinstance(blocked, dict) and str(blocked.get("id")) == str(m["id"]):
                # main's _close was blocked by THIS entry order (C11, the I7 exception):
                # it is settled here, on the entry side - never re-read as a close.
                data.pop("close_blocked", None)
        for key in ("working_order_id", "unresolved_ref"):
            eo.pop(key, None)                    # U holds them now
        if not fills:
            data.pop("entry_late_fills", None)
        await self.store.save(sess)
        for ref in given_up:
            await self._given_up_alert(sess, ref)

    async def _reconcile_entry(self, sess: dict, plan: L.SessionPlan | None = None) -> None:
        """One pass of the entry state machine (rows E1-E16, R1-R11).

        entering: held > 0 -> open for what the ledger holds (I5), U kept and re-checked
        each U_RETRY; held = 0 and U empty -> skipped (or R11 if anything ever filled);
        held = 0 and U non-empty -> stay entering, back off, alert once.
        open or later (E14/E16): U re-checked; a late fill grows the open position
        (folded at its own prices) until the 15:50 close starts; after that it is
        alerted (the follow-up close is the ADR-0022 build)."""
        entering = sess["status"] == "entering"
        await self._settle_unsettled(sess, adopt=entering)
        data = sess["data"]
        s, l = self._syms(sess)
        sq, lq = await self.broker.leg_quantities(s, l)          # I2: the ledger first
        held = min(sq, lq)
        u = data.get("unsettled") or []
        if entering:
            if held >= 1:
                eo = data.get("entry_order") or {}
                await self._settle_entry(sess, self._entry_work(
                    data, eo.get("status") or "interrupted", eo.get("detail") or "restart"))
                if u and not data.get("u_alerted"):
                    data["u_alerted"] = True
                    await self.store.save(sess)
                    await self._alert(f"QQQ entry order(s) {self._u_names(sess)} still "
                                      f"unresolved: settled the {held} spread(s) held as "
                                      f"open; the worker keeps cancelling the rest")
                return
            if u:
                if sq or lq:
                    data["entry_ever_held"] = True
                    await self.store.save(sess)
                why = (f"QQQ entry order(s) {self._u_names(sess)} not settled yet "
                       f"(cancel unconfirmed or state unknown); retrying before settling")
                if not data.get("u_alerted") and any(m.get("state") != "may_land" for m in u):
                    data["u_alerted"] = True
                    await self.store.save(sess)
                    await self._alert(f"{why} - the day stays entering")
                await self._entering_retry(sess, why)
                return
            eo = data.get("entry_order") or {}
            await self._log("QQQ entry reconciled with Alpaca (every entry order settled)",
                            level="warning")
            await self._settle_entry(sess, self._entry_work(
                data, eo.get("status") or "interrupted", eo.get("detail") or "restart"))
            return
        await self._fold_entry(sess, held)
        plan = plan or self.plan(sess["session_date"])
        if (u and plan is not None and self.clock.now() >= plan.final_close
                and not data.get("u_final_alerted")):
            data["u_final_alerted"] = True                       # I7 at the close
            await self.store.save(sess)
            await self._alert(f"QQQ entry order(s) {self._u_names(sess)} still unresolved "
                              f"at {plan.final_close:%H:%M}: a later fill would be neither "
                              f"booked nor closed - check the {_acct()} account")

    def _new_tranches(self, data: dict) -> list[tuple[int, float | None, dict]]:
        """Fills read since the last booking, per order: (n, net, legs) of the NEW part
        only - backed out of Alpaca's cumulative averages (I8)."""
        used = data.get("entry_used") or {}
        out = []
        for f in data.get("entry_late_fills") or []:
            u = used.get(f["id"]) or {"n": 0, "px": None, "legs": {}}
            d = int(f["n"]) - int(u.get("n") or 0)
            if d <= 0:
                continue
            un = int(u.get("n") or 0)

            def back(now, before):
                if now is None:
                    return None
                if un == 0:
                    return now
                return None if before is None else round((f["n"] * now - un * before) / d, 4)
            legs = {sym: back(px, (u.get("legs") or {}).get(sym))
                    for sym, px in (f.get("legs") or {}).items()}
            out.append((d, back(f.get("px"), u.get("px")),
                        {k: v for k, v in legs.items() if v is not None}))
        return out

    async def _fold_entry(self, sess: dict, held: int) -> None:
        """E14/E16 on an open day: book what the entry orders did since the position was
        booked. New fills first re-price the spreads booked without their own price, then
        grow the position at their own prices; a ledger above the position with no fill
        read yet grows it at the limit (I2, I5). Only before the first close is sent; after
        that it is alerted (the follow-up close is the ADR-0022 build)."""
        data = sess["data"]
        s, l = self._syms(sess)
        tranches = self._new_tranches(data)
        new_n = sum(n for n, _, _ in tranches)
        open_qty = int(data.get("open_qty") or 0)
        # Until a close ORDER is sent (a 15:50 close blocked by C11 sent none).
        fold_ok = sess["status"] == "open" and not data.get("closes")
        if not new_n and held <= open_qty:
            return
        if not fold_ok:
            if not data.get("late_entry_alerted"):
                data["late_entry_alerted"] = True
                await self.store.save(sess)
                await self._alert(f"QQQ entry filled more after the close began (fills "
                                  f"{new_n}, ledger {held} vs position {open_qty}): not in "
                                  f"the booked position - check the {_acct()} account")
            return
        data["entry_used"] = {f["id"]: {k: f.get(k) for k in ("n", "px", "legs")}
                              for f in data.get("entry_late_fills") or []}
        data["entry_fills_booked"] = int(data.get("entry_fills_booked") or 0) + new_n
        ids = data.get("trade_ids") or {}
        entry_qty = int(data.get("entry_quantity") or 0)
        credit = float(data.get("filled_credit") or 0.0)
        lots = data.get("entry_unpriced") or []
        pieces = [[n, px, legs] for n, px, legs in tranches]
        notes = []
        # 1) Re-price spreads booked without their own fill price (FIFO over the lots).
        for lot in lots:
            for p in pieces:
                if lot["n"] <= 0 or p[0] <= 0 or p[1] is None:
                    continue
                k = min(lot["n"], p[0])
                new = {"sell": p[2].get(s, p[1]),
                       "buy": p[2].get(l, 0.0 if s not in p[2] else max(0.0, p[2][s] - p[1]))}
                await self.store.reprice_open_legs(ids, k, {"sell": lot["sell"], "buy": lot["buy"]},
                                                   new)
                credit += k * (p[1] - lot["net"]) / max(1, entry_qty)
                lot["n"] -= k
                p[0] -= k
                notes.append(f"{k} re-priced {lot['net']:.2f} -> {p[1]:.2f}")
        lots = [x for x in lots if x["n"] > 0]
        # 2) New spreads from the fills read.
        for n, px, legs in pieces:
            if n <= 0:
                continue
            net = px if px is not None else data.get("limit_credit") or 0.0
            spx = legs.get(s, net)
            lpx = legs.get(l, 0.0 if s not in legs else max(0.0, legs[s] - net))
            await self.store.add_to_open_legs(ids, n, spx, lpx)
            credit = (credit * entry_qty + net * n) / (entry_qty + n)
            entry_qty += n
            open_qty += n
            if px is None:
                lots.append({"n": n, "net": round(net, 4), "sell": spx, "buy": lpx})
            notes.append(f"{n} more filled late @ {net:.2f}")
        # 3) The ledger holds more than that, with no fill read yet: at the limit.
        if held > open_qty:
            x = held - open_qty
            net = float(data.get("limit_credit") or 0.0)
            await self.store.add_to_open_legs(ids, x, net, 0.0)
            credit = (credit * entry_qty + net * x) / (entry_qty + x)
            entry_qty += x
            open_qty += x
            lots.append({"n": x, "net": round(net, 4), "sell": net, "buy": 0.0})
            notes.append(f"{x} more held (no fill read yet) @ {net:.2f} limit")
        grown = entry_qty - int(data.get("entry_quantity") or 0)
        if grown:
            self._book_fill_fees(data, grown)
        data.update(entry_quantity=entry_qty, open_qty=open_qty, filled_credit=round(credit, 4),
                    entry_unpriced=lots,
                    filled_credit_source="fill" if not lots else "limit")
        await self.store.save(sess)
        await self._alert(f"QQQ entry: {'; '.join(notes)}; the position is now {open_qty} "
                          f"spread(s) @ {credit:.2f} credit", info=True)

    async def _u_recheck(self, sess: dict, plan: L.SessionPlan) -> bool:
        """The E16 re-check on an open day, quiet through an Alpaca outage (I10): a
        failed read is logged and retried; one alert only if it keeps failing."""
        day = str(plan.day)
        try:
            await self._reconcile_entry(sess, plan)
            self._u_fail_since.pop(day, None)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the close path has its own handling
            now = self.clock.now()
            since = self._u_fail_since.setdefault(day, now)
            await self._log(f"QQQ entry re-check failed ({type(exc).__name__}); retrying",
                            level="info")
            down = (now - since).total_seconds()
            if down >= WATCH_ALERT_AFTER and day not in self._u_fail_alerted:
                self._u_fail_alerted.add(day)
                await self._alert(f"QQQ entry re-check cannot reach Alpaca for "
                                  f"{down / 60:.1f} min: entry order(s) "
                                  f"{self._u_names(sess)} may still fill - check the account")
            return False

    async def _entering_retry(self, sess: dict, why: str) -> None:
        """An entering day that can't be settled yet (an order may still rest or fill):
        log (when the reason changes, or once a minute), alert once if the final close
        has come, and back off before the next step retries (I10)."""
        now = self.clock.now()
        last_why, last_at = self._retry_logged
        if why != last_why or last_at is None or (now - last_at).total_seconds() >= 60:
            self._retry_logged = (why, now)
            await self._log(why, level="warning")
        plan = self.plan(sess["session_date"])
        if (plan and now >= plan.final_close
                and not sess["data"].get("entering_at_close_alerted")):
            sess["data"]["entering_at_close_alerted"] = True
            await self.store.save(sess)
            await self._alert(f"QQQ entry STILL unresolved at {plan.final_close:%H:%M} "
                              f"({why}): no close can run until it resolves - check the "
                              f"Alpaca account")
        await self.clock.sleep(self.p.reprice_seconds)

    async def _traded_flat(self, sess: dict, s: str, l: str, work: dict) -> None:
        """R10/R11: the entry filled, and the ledger is flat now. Alpaca's own
        liquidation is booked as a broker close at its prices (#51); anything else is
        an error with an alert - never a quiet skip (I6)."""
        n = int(work.get("filled") or 0)
        try:
            fills = await self.broker.broker_expiration_fills({s, l})
        except Exception:  # noqa: BLE001 - unknown: the error path below
            fills = {}
        fs, fl = fills.get(s), fills.get(l)
        if n >= 1 and fs and fl and fs.get("qty", 0) > 0 and fl.get("qty", 0) < 0:
            await self._open_position(sess, work, n)
            if await self._book_broker_liquidation(sess, s, l, ledger_open=0):
                if sess["status"] not in HOLDING:
                    return
                # Alpaca's fills explain only part: the rest is flat with no booked close.
                rest = int(sess["data"].get("open_qty") or 0)
                sess["status"] = "error"
                sess["reason"] = (f"{n - rest} spread(s) booked as Alpaca's liquidation; "
                                  f"the other {rest} were closed outside the runner with "
                                  f"no fill found - their P&L is unknown, book it by hand")
                await self.store.save(sess)
                await self._alert(f"QQQ spread {sess['session_date']}: {sess['reason']}")
                return
        sess["status"] = "error"
        sess["reason"] = (f"entry filled ({n or 'some'} spread(s)) and the account is flat "
                          f"now - P&L unknown, book it by hand")
        await self.store.save(sess)
        await self._alert(f"QQQ spread {sess['session_date']}: {sess['reason']}")

    async def _entering_after_close(self, sess: dict, *, stale: bool = False) -> None:
        """R9/R9b/R12: an entering day after the close (or on a later start). Every DAY
        order is terminal: look up each unsettled order (by id or ref) and the ledger.
        Held -> open (the after-close checks follow); a fill found -> R10/R11; lookups
        still failing -> error + alert; else skipped."""
        data = sess["data"]
        s, l = self._syms(sess)
        await self._settle_unsettled(sess, adopt=True)
        sq, lq = await self.broker.leg_quantities(s, l)
        eo = data.get("entry_order") or {}
        work = self._entry_work(data, eo.get("status") or "interrupted",
                                eo.get("detail") or "unresolved at the close")
        if min(sq, lq) >= 1:
            # A stale row is recorded only when the fills read at Alpaca are exactly what is
            # held: never at a guessed price, and never when Alpaca has closed part of it (the
            # booking would take the held spreads for the closed ones). Otherwise the caller's
            # "legs still held" error stands.
            if not stale or work["filled"] == work["priced"] == sq == lq:
                await self._settle_entry(sess, work)
            return
        if data.get("unsettled"):
            sess["status"] = "error"
            sess["reason"] = (f"entry order(s) {self._u_names(sess)} state unknown after "
                              f"the close (lookups failed) - check the Alpaca account")
            data["u_close_alerted"] = True                  # this is the I7 alert too
            await self.store.save(sess)
            await self._alert(f"QQQ spread {sess['session_date']}: {sess['reason']}")
            return
        if self._ever_filled(data, work) or sq or lq:
            await self._traded_flat(sess, s, l, work)
            return
        try:
            broker = await self.broker.broker_expiration_fills({s, l})
        except Exception:  # noqa: BLE001 - unknown: never a quiet skip
            broker = None
        if broker is None or (broker.get(s) or broker.get(l)):
            await self._traded_flat(sess, s, l, work)
            return
        await self._finish(sess, "skipped", "entry_unfilled (its order state was "
                                            "unresolved; nothing held at the close)")

    # ------------------------------------------------------------------ order work
    def _entry_deadline(self, plan: L.SessionPlan) -> datetime:
        """The entry order works until entry_deadline ET (final rule: 15:00), never past
        the final close (a half day's 12:50)."""
        hh, mm = map(int, self.p.entry_deadline.split(":"))
        return min(datetime.combine(plan.day, time(hh, mm), L.ET), plan.final_close)

    def _book_fill_fees(self, data: dict, spreads: int) -> None:
        """ADR-0012: add the same-day fee estimate for a fill of ``spreads`` spreads
        (two option contracts each) to the session's running total. The leg rows take
        their share at their final close (store.row_fee), so realized_pnl - the sum of
        the legs - is net of the same total once the day is closed."""
        fee = round(self.p.fees_per_contract * 2 * max(0, int(spreads)), 2)
        data["fees"] = round(float(data.get("fees") or 0.0) + fee, 2)
        data["fees_status"] = "estimated"

    def _entry_price(self, quotes: dict, s: str, l: str, attempt: int) -> dict | None:
        """The entry's limit for this try, from a fresh quote. ``entry_price`` "natural":
        the fresh natural credit (short bid - long ask), never below min_credit - no
        floor at the 10:30 signal's natural (the user, 2026-12-15). "mid" (rollback): the
        mid credit minus this try's concession. The legs' displayed top-of-book sizes
        are recorded with every try (log only)."""
        mid = L.mid_credit(quotes, s, l)
        if mid is None:
            return None
        info = {"mid": round(mid, 4), "legs": _leg_book(quotes, s, l),
                "decided_at": self.clock.now().isoformat()}
        if self.p.entry_price == "natural":
            natural = L.natural_credit(quotes, s, l)
            if natural is None:
                return None
            return {**info, "limit": L.natural_entry_limit(natural, self.p.min_credit),
                    "natural": round(natural, 4), "min_credit": round(self.p.min_credit, 2),
                    "concession": None}
        give = L.concession(attempt, self.p.mid_concessions)
        return {**info, "limit": L.mid_entry_limit(mid, give, self.p.min_credit),
                "concession": give}

    def _close_price(self, quotes: dict, s: str, l: str, attempt: int,
                     width: float) -> dict | None:
        """The mid rule for the close: current mid debit plus this try's concession,
        never above the width (the user's $1.00 cap). None without a usable quote (the
        resting order then stays as it is)."""
        mid = L.mid_debit(quotes, s, l)
        if mid is None:
            return None
        give = L.concession(attempt, self.p.mid_concessions)
        return {"limit": L.mid_close_limit(mid, give, width), "mid": round(mid, 4),
                "concession": give, "decided_at": self.clock.now().isoformat()}

    def _last_resort_price(self, quotes: dict, s: str, l: str, width: float) -> dict | None:
        """From 15:55 (user decision 2026-12-08): close at the takeable debit (short ask
        - long bid), never above the width. A long with no bid makes the takeable the
        short's ask, which still can't fill (nothing to sell the long into): both legs
        then expire worthless, as before."""
        takeable = L.takeable_debit(quotes, s, l)
        if takeable is None:
            return None
        return {"limit": L.last_resort_limit(takeable, width), "mid": L.mid_debit(quotes, s, l),
                "concession": None, "takeable": round(takeable, 4),
                "decided_at": self.clock.now().isoformat()}

    async def _send(self, s: str, l: str, qty: int, price: float, info: dict, opening: bool,
                    deadline: datetime, reprice, attempt: int, *,
                    track=None) -> tuple[dict, float, dict]:
        """Submit one spread order, riding out what isn't a real rejection, until the
        deadline (ADR-0010: "a 429 is never an order outcome"):
        - a 429 (refused, nothing landed): back off, re-price at the fresh mid, resend;
        - unknown_state (5xx or transport error: it may have landed): retry with the
          SAME ref, so an order that landed is resolved to rather than duplicated; if
          still unresolved at the deadline, look it up by its client_order_id and
          track it - never leave it resting untracked.
        An entry request leaves only at a price younger than PRICE_OLD, also a resend with the
        same ref, and never after the deadline: Pause, a price or a save can keep it waiting.
        Returns (submit result, the limit sent, its pricing info)."""
        ref, wait = None, 0
        gated = opening and self.gate is not None
        priced = (datetime.fromisoformat(info["decided_at"]) if info.get("decided_at")
                  else self.clock.now())         # None: a new price is needed in any case
        just_read = False
        while True:
            paused = await self._pause_read() if opening else False
            if paused is None:
                if self.clock.now() + timedelta(seconds=STUB_STEP) >= deadline:
                    return await self._resolve_opening_ref(
                        ref, {"transmitted": False, "too_late": True,
                              "detail": "Pause can't be read"}, price, info,
                        track=track, opening=opening)
                if (found := await self._arrived(ref)) is not None:
                    return found
                await self.clock.sleep(STUB_STEP)
                priced = None
                continue
            if paused:
                # Pause/Stop (E15): never transmit a NEW opening order - neither the
                # first, a resend nor a re-price replacement. An earlier submit whose
                # reply was lost (``ref``) may have landed: resolve it first.
                return await self._resolve_opening_ref(
                    ref, {"transmitted": False, "paused": True,
                          "detail": "entries paused by Pause/Stop"}, price, info,
                    track=track, opening=opening)
            if gated:
                over, price, info = await self._gate_ready(
                    ref, None, qty, price, info, deadline, track, lambda: reprice(attempt),
                    new_price=priced is None)
                if over is not None:
                    return over
                priced = self.clock.now()        # its age is the gate's to check from here on
            if opening and not gated and (
                    priced is None or not just_read and
                    (self.clock.now() - priced).total_seconds() >= PRICE_OLD):
                new, new_info = _pricing(await reprice(attempt))
                if new is not None:
                    price, info, priced = new, new_info, self.clock.now()
                    just_read = True             # reading it can take long: Pause once more, but
                    continue                     # a slow Pause doesn't make the price old again
                if (found := await self._arrived(ref)) is not None:
                    return found
                if self.clock.now() + timedelta(seconds=STUB_STEP) >= deadline:
                    return await self._resolve_opening_ref(
                        ref, {"transmitted": False, "too_late": True,
                              "detail": "no usable price"}, price, info, track=track)
                await self.clock.sleep(STUB_STEP)
                continue
            just_read = False
            kw = {"ref": ref} if ref is not None else {}
            pre = None
            if track is not None and ref is None and hasattr(self.broker, "new_ref"):
                # P5: the ref is saved in U BEFORE the POST - a stop or crash while it
                # is in flight leaves a ref recovery can look up, never an untracked order
                # (entries in data.unsettled, closes in data.close_unsettled - PR B).
                pre = await self.broker.new_ref(opening, qty)
                kw = {"ref": pre}
            saved_at, saves = None, 0
            while gated and (saved_at is None or self._older(saved_at, SAVED_BEFORE)):
                # The time of the request, for a lookup after a restart; saving it can take long.
                saved_at, saves = self.clock.now(), saves + 1
                if saves == 4:
                    await self._alert("QQQ entry waits: the app's database takes too long to save "
                                      "the order. No order is sent until it is faster")
                if ref or pre:
                    await track({"ref": ref or pre, "state": "unknown" if ref else "sending",
                                 "sent_at": saved_at.isoformat()})
                over, price, info = await self._gate_ready(ref, pre, qty, price, info, deadline,
                                                           track, lambda: reprice(attempt))
                if over is not None:
                    return over
            new = price                          # without a gate:
            for _ in range(0 if gated else 3):
                # Saved with the time of the request, for a lookup after a restart. Saving can take
                # long: then the price is read again, and a time that is too early saved again.
                at = self.clock.now()
                if track is not None and kw:
                    await track({**kw, "state": "sending" if pre else "unknown",
                                 "sent_at": at.isoformat()})
                late = opening and self.clock.now() >= deadline
                if (opening and not late
                        and (self.clock.now() - priced).total_seconds() >= PRICE_OLD):
                    new, new_info = _pricing(await reprice(attempt))
                    if new is None:
                        break
                    price, info, priced = new, new_info, self.clock.now()
                if late or (self.clock.now() - at).total_seconds() < SAVED_BEFORE:
                    break
            if new is None:
                if pre is not None:
                    await track({"ref": pre, "gone": True})        # it was never sent
                priced = None
                continue
            if opening and self.clock.now() >= deadline:
                if pre is not None:
                    await track({"ref": pre, "gone": True})        # it was never sent
                return await self._resolve_opening_ref(
                    ref, {"transmitted": False, "too_late": True,
                          "detail": "the entry window closed"}, price, info, track=track)
            with latency.order_context(limit=price, mid_at_send=info.get("mid"),
                                       natural_at_send=info.get("natural"),
                                       legs=info.get("legs"), attempt=attempt):
                sent = await self.broker.submit_spread(s, l, qty, price, opening, **kw)
            if (last := sent.get("ref") or kw.get("ref")):
                self._ended[last] = self.clock.now()      # answered or not: that can take long
            if opening:
                self._note_post(last, price, info)
                if (sent.get("transmitted")
                        and len({round(x[0], 2) for x in self._posted["tries"]}) > 1):
                    price, info = self._as_posted(await self.broker.get_order(sent["order_id"]))
            if sent.get("transmitted"):
                if pre is not None:
                    sent = {"ref": pre, **sent}
                return sent, price, info
            detail = str(sent.get("detail") or "")
            if pre is not None and not sent.get("unknown_state"):
                await track({"ref": pre, "gone": True})   # refused: nothing landed
            if sent.get("unknown_state") and sent.get("ref"):
                if track is not None:            # durable now
                    await track({"ref": sent["ref"], "state": "unknown",
                                 "sent_at": self._ended[sent["ref"]].isoformat()})
                ref = sent["ref"]
            elif (opening or track is not None) and sent.get("http_status") == 429:
                pass       # a 429 on a SAME-REF resend says nothing about the earlier
                           # submit, which may have landed: keep ``ref`` (I8; for a close
                           # too - else a second close goes out beside it, PR B I4)
            elif sent.get("http_status") == 429 or detail.startswith("earlier submit for ref"):
                if track is not None and ref is not None:
                    await track({"ref": ref, "gone": True})   # ended unfilled: settled
                ref = None                       # refused, or the earlier one ended unfilled
            elif (opening or track is not None) and ref is not None:
                # E8b: the resend was rejected (blocked, observer, 4xx) - no evidence
                # about the earlier submit: resolve it, never drop it.
                return await self._resolve_opening_ref(ref, sent, price, info, track=track,
                                                       opening=opening)
            else:
                return sent, price, info         # a real rejection: as before
            backoff = SEND_BACKOFF[min(wait, len(SEND_BACKOFF) - 1)]
            wait += 1
            if self.clock.now() + timedelta(seconds=backoff) >= deadline:
                if (opening or track is not None) and ref is not None:
                    return await self._resolve_opening_ref(ref, sent, price, info,
                                                           track=track, opening=opening)
                if ref is not None:
                    state, o = await self._look_up(ref)
                    if state == "found" and (o or {}).get("id"):
                        return ({"transmitted": True, "order_id": str(o["id"]), "ref": ref,
                                 "resolved": True}, price, info)
                    if state == "error":
                        await self._alert(f"QQQ order state UNKNOWN (ref {ref}): the submit "
                                          f"may have landed and the lookup failed - check "
                                          f"the {_acct()} account for it")
                return sent, price, info
            await self._log(f"QQQ order not placed ({detail or 'state unknown'}); retrying "
                            f"in {backoff:.0f} s", level="warning")
            await self.clock.sleep(backoff)
            if opening:
                if ref is None:
                    priced = None                # nothing landed: at a new price
            elif ref is None:                    # a close goes out in any case
                new, new_info = _pricing(await reprice(attempt))
                if new is not None:
                    price, info = new, new_info

    def _note_post(self, ref: str | None, price: float, info: dict) -> None:
        """An entry request has ended, answered or not. It used up the gate's "go"."""
        self._go_at = None
        if self._posted is None or ref is None or self._posted["ref"] != ref:
            self._posted = {"ref": ref, "tries": []}
        self._posted["tries"].append((price, info))

    def _as_posted(self, o: dict | None) -> tuple[float, dict]:
        """The price of the request that became this order: the same ref can go out at two."""
        tries = self._posted["tries"]
        try:
            limit = round(abs(float((o or {})["limit_price"])), 2)
        except (KeyError, TypeError, ValueError):
            return tries[0]
        return next((x for x in tries if round(x[0], 2) == limit), tries[0])

    async def _arrived(self, ref: str | None) -> tuple[dict, float, dict] | None:
        """While an entry has to wait: what ``_send`` returns when its lost order has landed."""
        if ref is None:
            return None
        state, o = await self.broker.order_by_ref(ref)
        if state != "found" or not (o or {}).get("id"):
            return None
        await self._found_alert(str(o["id"]))
        return ({"transmitted": True, "order_id": str(o["id"]), "ref": ref, "resolved": True},
                *self._as_posted(o))

    async def _resolve_opening_ref(self, ref: str | None, sent: dict, price: float,
                                   info: dict, *, track=None,
                                   opening: bool = True) -> tuple[dict, float, dict]:
        """An opening submit that won't be sent again while ``ref`` (an earlier submit
        whose reply was lost) is unresolved. Found -> hand it back as transmitted (the
        caller manages and cancels it); missing, also LANDS_WITHIN after the last request
        -> confirmed nothing landed (``sent`` stands); error -> unknown_state with the ref (it
        stays unsettled: I1)."""
        if ref is None:
            return sent, price, info
        state, o = await self._look_up(ref)
        if self._posted is not None and self._posted["ref"] == ref:
            price, info = self._as_posted(o)
        if state == "found" and (o or {}).get("id"):
            if opening:
                await self._found_alert(str(o["id"]))
            return ({"transmitted": True, "order_id": str(o["id"]), "ref": ref,
                     "resolved": True}, price, info)
        if state == "missing":
            if track is not None:
                await track({"ref": ref, "gone": True, "lost": opening})
            # Confirmed: nothing landed. Not a rejection by Alpaca (a close re-sends at
            # once, never counted toward the reject cap - PR B C3).
            return {**sent, "unknown_state": False, "not_landed": True}, price, info
        # (No alert here: do_entry alerts once for the unsettled order - I10.)
        return ({"transmitted": False, "unknown_state": True, "ref": ref,
                 "paused": bool(sent.get("paused")),
                 "detail": f"order ref {ref} state unknown (lookup failed; "
                           f"{sent.get('detail') or 'no reply'})"}, price, info)

    async def _poll_order(self, oid: str, window: float, fast: bool = True) -> dict | None:
        """Read the order on ``poll_steps`` (fast, then slower) until it is filled or
        terminal, or ``window`` seconds pass; returns the last read (None if it
        failed). ``fast=False`` reads once, at the window's end (the 1 s windows after
        the first: one read a second keeps within the request budget). Only observes:
        repricing, cancel-confirm and resend stay with the caller at the window's end."""
        end = self.clock.now() + timedelta(seconds=window)
        steps = (self.p.poll_steps if fast else ()) or (window,)
        reads, slow = 0, False
        while True:
            left = (end - self.clock.now()).total_seconds()
            step = steps[-1] if slow else steps[min(reads, len(steps) - 1)]
            await self.clock.sleep(max(0.0, min(step, left)))
            reads += 1
            o = await self.broker.get_order(oid)
            if o is None:
                slow = True                  # rate-limited or unreachable: back off
            st = order_status(o)
            if st == "filled" or st in TERMINAL_UNFILLED or self.clock.now() >= end:
                return o

    async def _work_order(self, s: str, l: str, qty: int, price, opening: bool,
                          deadline: datetime, reprice, *, cancel_at_deadline: bool,
                          track=None, fallback: float | None = None,
                          hard_deadline: datetime | None = None, on_refused=None) -> dict:
        """Submit and chase a limit until filled, terminal, or the deadline. Re-price
        (cancel-confirmed + fresh tagged resubmit) when the new limit moves >= 1 cent.

        ``price`` and what ``reprice(attempt)`` returns are a limit, or a pricing dict
        (``limit``, ``mid``, ``concession``, ``decided_at``) recorded per try. Window
        ``attempt`` rests ``quick_seconds`` for the first ``quick_tries``, then
        ``hold_seconds``, where a replacement waits ``min_replace_seconds`` after the
        last one; ``reprice`` gets the next window's number."""
        price, info = _pricing(price)
        out = {"status": "rejected", "filled": 0, "order_ids": [], "reprices": [],
               "fill_price": None, "leg_prices": {}, "last_limit": round(price, 2),
               "tries": [], "filled_by": {}}

        def sent_try(attempt: int, oid: str, info: dict) -> None:
            out["tries"].append({"attempt": attempt, "order_id": oid,
                                 "submitted_at": self.clock.now().isoformat(),
                                 **{k: info.get(k) for k in
                                    ("limit", "mid", "natural", "min_credit", "concession",
                                     "takeable", "legs", "decided_at")}})
        fills: list[tuple[int, float | None, dict]] = []

        def record(o: dict | None) -> int:
            n = filled_qty(o)
            if n > 0:
                fills.append((n, net_fill_price(o, opening), leg_fill_prices(o)))
                if opening and self.gate is not None:
                    self._gate_fills = sum(x[0] for x in fills)
                if (o or {}).get("id"):             # per order (PR B: what is booked)
                    out["filled_by"][str(o["id"])] = n
                    out.setdefault("filled_px", {})[str(o["id"])] = {
                        "net": net_fill_price(o, opening), "legs": leg_fill_prices(o)}
            return n

        def done(status: str, detail: str = "", working: str | None = None) -> dict:
            total = sum(n for n, _, _ in fills)
            priced = [(n, px) for n, px, _ in fills if px is not None]
            out.update(status=status, filled=total, detail=detail)
            if priced:
                out["fill_price"] = round(sum(n * px for n, px in priced) /
                                          sum(n for n, _ in priced), 4)
            num: dict[str, float] = {}
            den: dict[str, int] = {}
            for n, _, lp in fills:          # quantity-weight each leg across all fills
                for sym, px in lp.items():
                    num[sym] = num.get(sym, 0.0) + n * px
                    den[sym] = den.get(sym, 0) + n
            out["leg_prices"] = {sym: round(num[sym] / den[sym], 4) for sym in num}
            if working:
                out["working_order_id"] = working
            return out

        absorbed: dict | None = None       # a refusal the old-limit resend absorbed (C7a)

        def note_refused(r: dict, limit: float) -> dict:
            out.setdefault("refused", []).append({
                "at": self.clock.now().isoformat(), "limit": round(limit, 2),
                "http_status": r.get("http_status"), "detail": str(r.get("detail") or "")})
            return {**r, "limit": round(limit, 2)}

        remaining = qty
        sent, price, info = await self._send(s, l, remaining, price, info, opening, deadline,
                                             reprice, 0, track=track)
        out["last_limit"] = round(price, 2)
        if not sent.get("transmitted"):
            if sent.get("unknown_state") and sent.get("ref"):
                out["unresolved_ref"] = sent["ref"]
                # An entry: the entry side resolves it. A close: it stays in
                # close_unsettled and no new close goes out until it is resolved (I4).
                return done("cancel_unconfirmed" if opening else "unknown_state",
                            sent.get("detail", ""))
            if opening and sent.get("paused"):
                return done("paused", sent.get("detail", ""))
            if opening and (sent.get("gate") or sent.get("too_late")):
                return done("unfilled_by_deadline", sent.get("detail", ""))
            if not opening and sent.get("not_landed"):
                return done("not_landed", sent.get("detail", ""))
            if not opening and fallback is not None and self._definitive_refusal(sent):
                # C7: the replacement for a close just cancelled was refused outright -
                # resend at the cancelled order's limit at once, never "nothing resting".
                refusal = note_refused(sent, price)
                sent, price, info = await self._send(
                    s, l, remaining, fallback, {"limit": fallback, "decided_at":
                                                self.clock.now().isoformat()},
                    opening, self._fallback_deadline(deadline, hard_deadline),
                    _keep_limit(fallback), 0, track=track)
                out["last_limit"] = round(price, 2)
                if not sent.get("transmitted"):
                    if sent.get("unknown_state") and sent.get("ref"):
                        out["unresolved_ref"] = sent["ref"]
                        return done("unknown_state", sent.get("detail", ""))
                    if sent.get("not_landed"):
                        return done("not_landed", sent.get("detail", ""))
                else:
                    absorbed = refusal
            if not sent.get("transmitted"):
                if not opening and sent.get("http_status") == 429:
                    return done("rate_limited", sent.get("detail", ""))   # C7c: not a reject
                return done("rejected", sent.get("detail", "not transmitted"))
        oid = sent["order_id"]
        out["order_ids"].append(oid)
        attempt = 0
        replaced_at = self.clock.now()
        sent_try(attempt, oid, info)
        try:
            if track is not None:      # inside the try: a stop here still cancels it
                await track({"id": oid, "ref": sent.get("ref"), "state": "resting"})
            if absorbed is not None and on_refused is not None:   # counted / paced
                await on_refused({**absorbed, "kept_id": oid, "kept_limit": round(price, 2)})
            absorbed = None
            while True:
                left = (deadline - self.clock.now()).total_seconds()
                span = (self.p.quick_seconds if attempt < self.p.quick_tries
                        else self.p.hold_seconds)
                o = await self._poll_order(oid, max(0.0, min(span, left)), fast=attempt == 0)
                attempt += 1
                st = order_status(o)
                if st == "filled":
                    record(o)
                    return done("filled")
                if st in TERMINAL_UNFILLED:
                    record(o)
                    return done(f"order_{st}", str((o or {}).get("status")))
                if opening and (self._manage_only or await self._entries_paused()):
                    # Pause/Stop during the entry: no more re-pricing. Cancel the resting
                    # order (confirmed) and keep what filled (E9/E10).
                    final = await self.broker.cancel_confirmed(oid)
                    if final is None or order_status(final) not in TERMINAL:
                        return done("cancel_unconfirmed", order_status(final) if final
                                    else "unknown", working=oid)
                    record(final)
                    if order_status(final) == "filled" or sum(n for n, _, _ in fills) >= qty:
                        return done("filled")
                    return done("paused", "entries paused by Pause/Stop")
                if self.clock.now() >= deadline:
                    if not cancel_at_deadline:
                        # Left working: its fills so far are recorded (filled_by, at their
                        # own prices) so the deadline's settle books that part as what it
                        # is - never at the limit, never left "unbooked" (CODE REVIEWER).
                        # KNOWN GAP (a), hold_to_expiry OFF only: a fill landing AFTER this
                        # poll and before the settle's ledger read is booked at last_limit
                        # (qty 1: the limit price; qty >= 2: the order can be left
                        # filled_unbooked, the rest held into expiry). See "Known gaps" in
                        # docs/qqq-close-hardening-table.md; the fix is the FILL-activities
                        # redesign, required before the 15:50 close runs with qty > 1.
                        record(o)
                        return done("working_at_deadline", working=oid)
                    final = await self.broker.cancel_confirmed(oid)
                    if opening and (final is None or order_status(final) not in TERMINAL):
                        return done("cancel_unconfirmed", order_status(final) if final
                                    else "unknown", working=oid)       # E12
                    record(final)
                    if order_status(final) == "filled" or sum(n for n, _, _ in fills) >= qty:
                        return done("filled")
                    return done("unfilled_by_deadline", order_status(final))
                new, info = _pricing(await reprice(attempt))
                if self.clock.now() >= deadline:
                    continue                     # never start a late replacement
                if new is None or round(new, 2) == round(price, 2):
                    continue
                if (attempt > self.p.quick_tries and (self.clock.now() - replaced_at)
                        .total_seconds() < self.p.min_replace_seconds):
                    continue                     # hold phase: the request budget's guard
                if opening and self._pause_unread:
                    continue                     # the resting order stays until Pause can be read
                if opening and self.gate is not None and (not await self._gate_replace(
                        remaining - filled_qty(o), price, new) or self._pause_unread
                        or self.clock.now() >= deadline):
                    continue                     # the resting order stays as it is
                if not opening and not self._close_may_cancel():
                    continue      # C7a/b: capped or backing off - the resting close stays
                final = await self.broker.cancel_confirmed(oid)
                if final is None or order_status(final) not in TERMINAL_UNFILLED | {"filled"}:
                    continue                     # cancel unconfirmed: never send a second order
                remaining -= record(final)
                if track is not None and not filled_qty(final):
                    # Confirmed terminal and unfilled: out of U now. One with a fill
                    # stays, so a stop before _work_order returns still books it at
                    # its own price (recovery re-reads it).
                    await track({"id": oid, "gone": True})
                if remaining <= 0 or order_status(final) == "filled":
                    return done("filled")
                out["reprices"].append({"at": self.clock.now().isoformat(),
                                        "from": round(price, 2), "to": round(new, 2)})
                old_limit = price
                price = new
                out["last_limit"] = round(price, 2)
                sent, price, info = await self._send(s, l, remaining, price, info, opening,
                                                     deadline, reprice, attempt, track=track)
                out["last_limit"] = round(price, 2)
                if not sent.get("transmitted"):
                    if sent.get("unknown_state") and sent.get("ref"):
                        out["unresolved_ref"] = sent["ref"]
                        return done("cancel_unconfirmed" if opening else "unknown_state",
                                    sent.get("detail", ""))
                    if opening and sent.get("paused"):
                        return done("paused", sent.get("detail", ""))
                    if opening and (sent.get("gate") or sent.get("too_late")):
                        return done("unfilled_by_deadline", sent.get("detail", ""))
                    if not opening and sent.get("not_landed"):
                        return done("not_landed", sent.get("detail", ""))
                    if not opening and self._definitive_refusal(sent):
                        # C7a: the re-priced replacement was refused outright - resend at
                        # the cancelled order's limit in the same step (bounded: once), so
                        # the day never sits with no resting close (~1 s gap, accepted).
                        out["reprices"][-1]["refused_kept"] = round(old_limit, 2)
                        refusal = note_refused(sent, price)
                        sent, price, info = await self._send(
                            s, l, remaining, old_limit,
                            {"limit": old_limit, "decided_at": self.clock.now().isoformat()},
                            opening, self._fallback_deadline(deadline, hard_deadline),
                            _keep_limit(old_limit), attempt, track=track)
                        out["last_limit"] = round(price, 2)
                        if sent.get("transmitted"):
                            absorbed = refusal
                if not sent.get("transmitted"):
                    if not opening and sent.get("unknown_state") and sent.get("ref"):
                        out["unresolved_ref"] = sent["ref"]
                        return done("unknown_state", sent.get("detail", ""))
                    if not opening and sent.get("not_landed"):
                        return done("not_landed", sent.get("detail", ""))
                    if not opening and sent.get("http_status") == 429:
                        return done("rate_limited", sent.get("detail", ""))
                    return done("rejected_on_reprice", sent.get("detail", ""))
                oid = sent["order_id"]
                out["order_ids"].append(oid)
                if track is not None:
                    await track({"id": oid, "ref": sent.get("ref"), "state": "resting"})
                if absorbed is not None and on_refused is not None:
                    await on_refused({**absorbed, "kept_id": oid,
                                      "kept_limit": round(price, 2)})
                absorbed = None
                replaced_at = self.clock.now()
                sent_try(attempt, oid, info)
        except BaseException:
            # Worker stopped or a step failed: never leave an untracked order resting.
            try:
                await asyncio.shield(self.broker.cancel_confirmed(oid))
            except Exception:  # noqa: BLE001
                logger.exception("cancel after interruption failed for %s", oid)
            raise

    def _fallback_deadline(self, deadline: datetime, hard: datetime | None) -> datetime:
        """The old-limit resend's send window: FALLBACK_SEND_WINDOW from now (a 429 burst),
        never past ``hard`` (before the bell)."""
        out = max(deadline, self.clock.now() + timedelta(seconds=FALLBACK_SEND_WINDOW))
        return min(out, hard) if hard is not None else out

    @staticmethod
    def _definitive_refusal(sent: dict) -> bool:
        """A close send Alpaca refused outright - nothing landed: a 429, or a 422 that is
        not "position intent mismatch" (the account no longer holds it). Never a lost reply
        (unknown_state: it may have landed - B1's I4) or a confirmed not-landed."""
        if sent.get("transmitted") or sent.get("unknown_state") or sent.get("not_landed"):
            return False
        code, detail = sent.get("http_status"), str(sent.get("detail") or "")
        return code == 429 or (code == 422 and "intent mismatch" not in detail)

    def _close_may_cancel(self) -> bool:
        """C7a/b: a resting close may be cancelled to re-price it only when the
        replacement may be sent: not capped, not inside a counted refusal's back-off, not
        inside the pause after an absorbed 429. Otherwise the resting close stays."""
        now = self.clock.now()
        return (self._close_rejects < CLOSE_MAX_REJECTS
                and (self._close_retry_at is None or now >= self._close_retry_at)
                and (self._close_reprice_hold is None or now >= self._close_reprice_hold))

    async def _absorbed_refusal(self, sess: dict, r: dict, s: str, l: str) -> None:
        """C7a: a close send refused outright whose old-limit resend landed - a close
        rests, but the refusal is never silent: a 422 counts toward CLOSE_MAX_REJECTS with
        its back-off (B1's rule; at the cap the day is abandoned, C7d), so a price Alpaca
        keeps refusing is not retried without end. A 429 is never counted (C7c): it only
        pauses re-pricing for CLOSE_REJECT_BACKOFF[0]."""
        if r.get("http_status") == 429:
            self._close_reprice_hold = self.clock.now() + timedelta(
                seconds=CLOSE_REJECT_BACKOFF[0])
            await self._log(f"QQQ close re-price to {r.get('limit')} rate-limited by Alpaca "
                            f"(429): the close stays working at the previous limit; "
                            f"re-pricing paused {CLOSE_REJECT_BACKOFF[0]:.0f} s",
                            level="warning")
            return
        await self._rejected_close(
            sess, {"detail": f"{r.get('detail') or 'refused'} at {r.get('limit')}"}, s, l,
            working=(r.get("kept_id"), r.get("kept_limit")))

    # ------------------------------------------------------------------ closes
    @staticmethod
    def _close_refused(status) -> bool:
        """A close Alpaca refused at submit ("rejected...") or accepted and then killed
        (order_rejected / order_canceled / order_expired): either way nothing is working
        and the re-attempt backs off and is capped (the 12-03 pattern)."""
        st = str(status or "")
        return st.startswith("rejected") or st in REFUSED_AFTER_ACCEPT

    async def do_final_close(self, plan: L.SessionPlan, sess: dict) -> None:
        started = self.clock.now().isoformat()
        result = await self._close(plan, sess, deadline=plan.close_deadline,
                                   cancel_at_deadline=False)
        # Marked done only once the close actually ran; an exception retries it.
        sess["data"]["final_close"] = {"done": True, "status": result, "at": started}
        await self.store.save(sess)
        # "residual_leg": no close was sent (it has its own alert), so none is working.
        if sess["status"] in HOLDING and result not in ("capped", "backoff", "residual_leg",
                                                        "cancel_unconfirmed", "close_unknown",
                                                        "not_landed", "adopted",
                                                        "rate_limited", "fold_pending"):
            if self._close_refused(result):
                last = (sess["data"].get("closes") or [{}])[-1]
                await self._alert(f"QQQ spread close REJECTED by Alpaca at "
                                  f"{self.clock.now():%H:%M} ET: {last.get('detail', '')} "
                                  f"- the spread is still open; re-attempts back off")
            else:
                await self._alert(f"QQQ spread NOT flat at {plan.close_deadline:%H:%M} ET "
                                  f"({_acct()}): the close order is left working - "
                                  f"check the account")

    async def _close(self, plan: L.SessionPlan, sess: dict, *,
                     deadline: datetime, cancel_at_deadline: bool,
                     fallback_limit: float | None = None,
                     pre_read: tuple | None = None) -> str:
        data = sess["data"]
        s, l = self._syms(sess)
        # PR B: every close order this day sent and not known terminal (I1, I4). One
        # that filled is booked at its own prices; while one's state is unknown, no
        # new close is sent (only looked up again, backing off).
        state, resting = await self._resolve_close_unsettled(sess)
        if state == "done":
            return "closed"
        if state == "unknown":
            return "close_unknown"
        known = {str(i) for c in data.get("closes") or [] for i in c.get("order_ids") or []}
        adopt = [i for i in resting if i not in known]
        if adopt:
            # A close this worker didn't send (a restart while it rested, M10): adopt it
            # and let the watcher manage it - never cancel-and-resend it at once.
            m = next(x for x in data.get("close_unsettled") or [] if x.get("id") == adopt[0])
            data.setdefault("closes", []).append({
                "stage": "final", "status": "working_at_deadline", "adopted": True,
                "working_order_id": adopt[0], "order_ids": [adopt[0]], "filled": 0,
                "fill_price": None, "leg_prices": {}, "last_limit": m.get("limit")})
            sess["status"] = "closing"
            await self.store.save(sess)
            await self._log(f"QQQ close {adopt[0]} found resting after a restart: adopted, "
                            f"not re-sent", level="warning")
            return "adopted"
        # The rejected-close cap and backoff hold for EVERY submit, including a rerun
        # of the 15:50 close after an error, not only the watcher's re-attempts. Checked
        # FIRST, so a capped or backed-off call can never cancel a resting close and
        # then send nothing.
        if self._close_rejects >= CLOSE_MAX_REJECTS:
            return "capped"
        if self._close_retry_at is not None and self.clock.now() < self._close_retry_at:
            return "backoff"
        blocked = data.get("close_blocked")
        # C7b: after the last resort's cancel, its listing (read before it) is reused,
        # less the order it cancelled - no read between that cancel and the send.
        listed = ([o for o in pre_read[3] if str(o.get("id")) != str(pre_read[4])]
                  if pre_read else await self.broker.working_orders({s, l}))
        if isinstance(blocked, dict) and blocked.get("id") and not any(
                str(o.get("id")) == str(blocked["id"]) for o in listed):
            listed.append({"id": blocked["id"]})         # re-check it even if unlisted
        for rid in resting:                               # a close in U the listing lags on
            if not any(str(o.get("id")) == rid for o in listed):
                listed.append({"id": rid})
        for o in listed:                                          # never two closes at once
            final = await self.broker.cancel_confirmed(o["id"])
            if final is None or order_status(final) not in TERMINAL_UNFILLED | {"filled"}:
                # It may still fill: no new close until its cancel is confirmed (C11).
                # The watcher retries this cancel (data.close_blocked), backing off.
                msg = (f"QQQ close: the cancel of working order {o['id']} is not confirmed; "
                       f"no new close is sent until it is - check the {_acct()} account")
                first_time = not data.get("close_blocked")
                data["close_blocked"] = {"id": str(o["id"])}
                await self.store.save(sess)
                if first_time:
                    await self._alert(msg)
                else:
                    await self._log(msg, level="warning")
                return "cancel_unconfirmed"
            if filled_qty(final) > 0 and not o.get("opening"):
                # It filled (before or during the cancel): book THAT close at its own
                # prices, never as "already flat" with no P&L.
                data.pop("close_blocked", None)
                result = await self._settle_close(sess, self._found_close(data, final), "final")
                if sess["status"] not in HOLDING:
                    return result
        if data.pop("close_blocked", None):
            await self.store.save(sess)
        # The last resort read the ledger and account just BEFORE cancelling its resting
        # close (C7b): reuse them - a read failing right after that cancel must never leave
        # the day with no resting close.
        lsq, llq = (pre_read[0], pre_read[1]) if pre_read else \
            await self.broker.leg_quantities(s, l)              # what the app's orders hold
        if 0 < min(lsq, llq) < int(data.get("open_qty") or 0):
            # Alpaca liquidated part of it (the ledger counts its close): book that part
            # at Alpaca's prices first, so the app's own close books only the rest.
            await self._book_broker_liquidation(sess, s, l, ledger_open=min(lsq, llq))
        acct = pre_read[2] if pre_read else await self._account_legs(s, l)   # the account
        if (lsq or llq) and acct == (0, 0):
            # Flat is irreversible here ("closed outside", no close sent): confirm it
            # with a second read before believing it.
            await self.clock.sleep(FLAT_CONFIRM_DELAY)
            acct = await self._account_legs(s, l)
        asq, alq = acct if acct is not None else (lsq, llq)
        # Never close more than the account holds: an untagged order placed outside
        # the app may have closed some or all of it (the ledger cannot see that).
        sq, lq = min(lsq, asq), min(llq, alq)
        if (lsq or llq) and not (sq or lq):
            if await self._book_broker_liquidation(sess, s, l):
                return "broker_liquidation"
            await self._closed_outside(sess, lsq, llq)
            return "closed_outside"
        if (sq, lq) != (lsq, llq):
            msg = (f"QQQ account holds short {asq}/long {alq}, the app's orders short "
                   f"{lsq}/long {llq}: closing only what the account holds")
            day = str(sess["session_date"])
            if day in self._partial_alerted:
                await self._log(msg, level="warning")
            else:
                # An unexplained partial external close: the user must see it (once).
                self._partial_alerted.add(day)
                await self._alert(f"{msg} - part of the spread was closed outside the app; "
                                  f"book that part by hand ({_acct()})")
        qty = min(sq, lq)
        open_qty = int(data.get("open_qty") or 0)
        if not data.get("closes") and qty > open_qty:
            if self._entry_pending(sess) and self.clock.now() < plan.close_deadline:
                # C15: the ledger holds more than the booked position (an entry fill not
                # folded yet) before the first close: send nothing - the entry re-check
                # folds it at its own prices first, so the close books what it sends.
                # Bounded: only while entry work is left to fold it, and never past 15:55.
                await self._log(f"QQQ close waits: the ledger holds {qty}, the position "
                                f"{open_qty} - folding the entry fill first",
                                level="warning")
                return "fold_pending"
            if not data.get("c15_unfolded_alerted"):
                # Nothing will fold it (no entry order or fill left to settle), or 15:55:
                # close everything held - never a day left open waiting - and say once
                # that the excess isn't booked.
                data["c15_unfolded_alerted"] = True
                await self.store.save(sess)
                await self._alert(
                    f"QQQ: the {_acct()} account and the app's orders hold {qty} spreads, the "
                    f"booked position {open_qty} - closing all {qty}; the {qty - open_qty} "
                    f"unbooked contract(s) (entry and close) need booking by hand")
        if qty < 1:
            if sq or lq:
                msg = (f"QQQ residual leg (short {sq}, long {lq}) cannot be closed as a "
                       f"spread - check the {_acct()} account")
                day = str(sess["session_date"])
                if day in self._residual_alerted:
                    await self._log(msg, level="warning")
                else:
                    self._residual_alerted.add(day)            # once a day (C9)
                    await self._alert(msg)
                return "residual_leg"
            # The ledger counts Alpaca's own expiration risk close: book it at Alpaca's
            # fill prices instead of closing the records unpriced.
            if await self._book_broker_liquidation(sess, s, l):
                return "broker_liquidation"
            await self._mark_flat(sess, "already flat at Alpaca")
            return "nothing_open"
        width = abs(data["signal"]["long_strike"] - data["signal"]["short_strike"])

        async def limit(attempt: int):
            q = await self.feed.option_quotes([s, l], plan.day)
            if self.clock.now() >= plan.close_deadline:      # the 15:55 last resort
                return self._last_resort_price(q, s, l, width)
            return self._close_price(q, s, l, attempt, width)

        first = await limit(0)
        if first is None:                        # no usable quote: close at the width cap
            first = {"limit": round(width, 2), "mid": None, "concession": None,
                     "decided_at": self.clock.now().isoformat()}
        price = first["limit"]
        sess["status"] = "closing"
        await self.store.save(sess)
        label = "final"
        await self._log(f"QQQ {label} close: buy back {qty} x {s}/{l} @ {price:.2f} debit "
                        f"({_acct()})", category="trade")
        decided = datetime.fromisoformat(first["decided_at"]).timestamp()
        with latency.decided(f"qqq_close/{plan.day.isoformat()}", at=decided):
            work = await self._work_order(s, l, qty, first, False, deadline, limit,
                                          cancel_at_deadline=cancel_at_deadline,
                                          track=lambda m: self._close_track(sess, m),
                                          fallback=fallback_limit,
                                          hard_deadline=plan.close - timedelta(seconds=10),
                                          on_refused=lambda r: self._absorbed_refusal(
                                              sess, r, s, l))
        data.setdefault("closes", []).append({"stage": label, **work})
        if work.get("status") in ("unknown_state", "not_landed") and work.get("filled"):
            # A re-priced order filled in part before its replacement's reply was lost:
            # book THAT part at its own prices now (the record carries its fill price,
            # so nothing else would) - the rest is re-closed as usual (review, B1).
            await self._settle_close(sess, {**work, "working_order_id": None}, label)
            await self._close_settled(sess, work)
            if sess["status"] not in HOLDING:
                return "closed"
        if work.get("status") == "unknown_state":
            # The reply was lost and the lookup failed: it stays in close_unsettled; no
            # new close until it is resolved (I4). Never booked at the limit (C6, C10).
            await self.store.save(sess)
            await self._close_unknown_alert(sess, work.get("unresolved_ref"))
            return "close_unknown"
        if work.get("status") == "not_landed":
            await self.store.save(sess)       # nothing landed: the watcher re-sends it
            return "not_landed"
        if work.get("status") == "rate_limited":
            await self.store.save(sess)       # C7c: refused, nothing landed - no reject
            return "rate_limited"
        if self._close_refused(work.get("status")):
            if await self._rejected_close(sess, work, s, l):
                await self._close_settled(sess, work)
                return "closed_outside"
        result = await self._settle_close(sess, work, label)
        await self._close_settled(sess, work)
        return result

    async def _close_track(self, sess: dict, m: dict) -> None:
        """Persist a close order the moment it may exist (its ref before the POST, its
        id once known), until its state is confirmed terminal or a lookup says it never
        landed (I1, P5): a lost reply, a restart or a kill never loses it (PR B)."""
        u = sess["data"].setdefault("close_unsettled", [])
        ref = m.get("ref")
        hit = next((x for x in u if (m.get("id") and x.get("id") == m.get("id"))
                    or (ref and x.get("ref") == ref)), None)
        if m.get("gone"):
            if hit is not None:
                u.remove(hit)
        elif hit is not None:
            hit.update({k: v for k, v in m.items() if v is not None})
        else:
            u.append({"id": m.get("id"), "ref": ref, "side": "close", "state": m.get("state"),
                      **({"sent_at": m["sent_at"]} if m.get("sent_at") else {})})
        if not u:
            sess["data"].pop("close_unsettled", None)
        await self.store.save(sess)

    async def _close_settled(self, sess: dict, work: dict) -> None:
        """A close work's orders are known now: the terminal ones leave close_unsettled
        (after they were booked); a working one stays, as resting."""
        working = work.get("working_order_id")
        for oid in work.get("order_ids") or []:
            if oid != working:
                await self._close_track(sess, {"id": oid, "gone": True})

    async def _close_unknown_alert(self, sess: dict, ref: str | None) -> None:
        """One alert per close ref whose state is unknown (I10)."""
        seen = sess["data"].setdefault("close_u_alerted", [])
        if not ref or ref in seen:
            return
        seen.append(ref)
        await self.store.save(sess)
        await self._alert(f"QQQ close order state UNKNOWN (ref {ref}): it may have landed and "
                          f"the lookup failed - no new close is sent until it is resolved; "
                          f"check the {_acct()} account")

    # KNOWN GAP (b) - docs/qqq-close-hardening-table.md "Known gaps"; hold_to_expiry OFF only:
    # a split fill across a re-priced pair (A part-filled and cancelled, W part-booked then
    # filled more) is priced at W's cumulative average (len(filled_by) != 1 is skipped here).
    # The follow-up redesign (multi-lot closes booked from Alpaca's per-fill FILL activities)
    # is required before the 15:50 close is turned back on (hold_to_expiry OFF) with qty > 1.
    @staticmethod
    def _unbooked_part_prices(data: dict, work: dict, net: float,
                              legs: dict) -> tuple[float, dict]:
        """A single close order booked in part before (``b`` of its fills, at its average
        then) has filled more since: Alpaca's averages are cumulative over all its fills, so
        the new part is priced as (n x avg_now - b x avg_booked) / (n - b), per leg and net
        (as sweep_price) - never the blended average (CODE REVIEWER on #188)."""
        fb = work.get("filled_by") or {}
        if len(fb) != 1:
            return net, legs
        oid, n = next(iter(fb.items()))
        n, b = int(n or 0), int(_booked_map(data).get(str(oid)) or 0)
        then = (data.get("close_booked_px") or {}).get(str(oid))
        now = (work.get("filled_px") or {}).get(str(oid))
        if not (0 < b < n and then and now):
            return net, legs

        def part(avg_now, avg_then):
            if avg_now is None or avg_then is None:
                return None
            return round((n * float(avg_now) - b * float(avg_then)) / (n - b), 4)
        new_legs = {sym: v for sym, px in (now.get("legs") or {}).items()
                    if (v := part(px, (then.get("legs") or {}).get(sym))) is not None}
        new_net = part(now.get("net"), then.get("net"))
        return (new_net if new_net is not None else net), (new_legs or legs)

    @staticmethod
    def _close_booked(data: dict, oid: str, filled: int | None = None) -> bool:
        """True once _settle_close booked this close order's fills - all ``filled`` of them
        (a close booked 1 of 2 that filled the rest later is not booked: CODE REVIEWER)."""
        booked = _booked_map(data).get(str(oid))
        if booked is None:
            return False
        return filled is None or int(filled) <= int(booked)

    async def _resolve_close_unsettled(self, sess: dict) -> tuple[str, list[str]]:
        """Under the day's lock, on the stored session (refreshed in place when the lock is
        taken here) - see _resolve_close_unsettled_locked."""
        lock = _close_u_lock(self.key, sess["session_date"])
        refresh = not lock.held_by_me()
        async with lock:
            if refresh:
                _refresh_in_place(sess, await self.store.get_session(self.key,
                                                                     sess["session_date"]))
            return await self._resolve_close_unsettled_locked(sess)

    async def _resolve_close_unsettled_locked(self, sess: dict) -> tuple[str, list[str]]:
        """Look up every close order in data.close_unsettled (PR B; ARCHITECT's U for the
        close side): a ref resolves from the open-orders listing by its client_order_id
        first (C5), else by a lookup (missing -> it never landed: out; error -> stays,
        state unknown: I1). A known id is read: filled or ended with fills -> booked at
        its own prices (C1, C6, C10, C13) and out; ended unfilled -> out; working ->
        resting. Returns ("done", []) when booking closed the day, ("unknown", ...) while
        any member's state is unknown (no new close may go out: I4), else ("ok", the
        resting ids)."""
        data = sess["data"]
        u = data.get("close_unsettled") or []
        if not u:
            return "ok", []
        from app.broker import alpaca_client as ac
        s, l = self._syms(sess)
        now = self.clock.now()
        listed: list[dict] | None = None
        unknown, resting = False, []
        for m in list(u):
            nxt = m.get("next")
            if m.get("state") == "unknown" and nxt and now < datetime.fromisoformat(nxt):
                unknown = True                   # looked up recently: back off (I10)
                continue
            if not m.get("id"):
                if listed is None:
                    listed = await self.broker.working_orders({s, l})
                hit = next((o for o in listed if m.get("ref")
                            and o.get("client_order_id") == ac.tag(m["ref"])), None)
                if hit is not None:
                    m.update(id=str(hit["id"]), state="resting")
                else:
                    asked = self.clock.now()
                    state, o = await self.broker.order_by_ref(m["ref"])
                    if state == "missing" and self._may_land(m, asked, sess["session_date"]):
                        m["state"] = "may_land"
                        unknown = True           # no new close beside it (I4)
                        continue
                    if state == "missing":
                        u.remove(m)              # confirmed: it never landed
                        continue
                    if state != "found" or not (o or {}).get("id"):
                        m.update(state="unknown", next=(now + timedelta(
                            seconds=CLOSE_U_RETRY)).isoformat())
                        unknown = True
                        await self._close_unknown_alert(sess, m.get("ref"))
                        continue
                    m["id"] = str(o["id"])
            o = await self.broker.get_order(m["id"])
            if o is None:                        # unreadable: stays unknown (I1)
                m.update(state="unknown", next=(now + timedelta(seconds=CLOSE_U_RETRY))
                         .isoformat())
                unknown = True
                continue
            if order_status(o) in TERMINAL_UNFILLED | {"filled"}:
                if filled_qty(o) > 0 and not self._close_booked(data, m["id"], filled_qty(o)):
                    # The member stays in close_unsettled until the booking is recorded
                    # (close_booked, in _settle_close's own save): a failed ledger read or a
                    # lagging ledger never drops a filled close unbooked (CODE REVIEWER).
                    rec = self._found_close(data, o)
                    try:
                        await self._settle_close(sess, rec, "final")
                    except BaseException:
                        data["closes"].remove(rec)
                        raise
                    if not self._close_booked(data, m["id"], filled_qty(o)):
                        data["closes"].remove(rec)        # the ledger lags: next pass
                        m["state"] = "filled_unbooked"
                        unknown = True                    # no new close beside it (I4)
                        continue
                    u.remove(m)
                    if sess["status"] not in HOLDING:
                        if not u:
                            data.pop("close_unsettled", None)
                        await self.store.save(sess)
                        return "done", []
                    continue
                u.remove(m)
                continue
            lim = o.get("limit_price", o.get("price"))
            m.update(state="resting", limit=abs(float(lim)) if lim not in (None, "") else None)
            m.pop("next", None)
            resting.append(m["id"])
        if not u:
            data.pop("close_unsettled", None)
        await self.store.save(sess)
        return ("unknown" if unknown else "ok"), resting

    async def _rejected_close(self, sess: dict, work: dict, s: str, l: str, *,
                              working: tuple | None = None) -> bool:
        """A close Alpaca refused. "position intent mismatch ... inferred *_to_open"
        means the account no longer holds the position: confirm with the account and
        stop for good. Any other rejection backs off and is capped. True when the
        spread turned out to be closed outside the app. ``working`` (id, limit): a
        close of ours still rests (a refused re-price the old-limit resend absorbed)."""
        detail = str(work.get("detail") or "")
        # Count it and set the backoff FIRST: nothing after this (an account re-check
        # that times out or hits a 429) may skip the cap.
        self._close_rejects += 1
        wait = CLOSE_REJECT_BACKOFF[min(self._close_rejects, len(CLOSE_REJECT_BACKOFF)) - 1]
        self._close_retry_at = self.clock.now() + timedelta(seconds=wait)
        if "intent mismatch" in detail and "_to_open" in detail:
            first = await self._account_legs(s, l)
            if first == (0, 0):
                await self.clock.sleep(FLAT_CONFIRM_DELAY)
                if await self._account_legs(s, l) == (0, 0):   # flat confirmed twice
                    if await self._book_broker_liquidation(sess, s, l):
                        return True
                    lsq, llq = await self.broker.leg_quantities(s, l)
                    await self._closed_outside(sess, lsq, llq)
                    return True
            # Unreadable or not flat: "flat not confirmed", so the backoff applies.
        kept = (f"; the close {working[0]} stays working at {working[1]:.2f}"
                if working and working[0] and working[1] is not None else "")
        await self._log(f"QQQ close rejected ({self._close_rejects}/{CLOSE_MAX_REJECTS}): "
                        f"{detail}{kept}; next try in {wait:.0f} s", level="warning")
        if self._close_rejects >= CLOSE_MAX_REJECTS and not self._close_cap_alerted:
            self._close_cap_alerted = True
            sess["data"]["close_abandoned"] = {"at": self.clock.now().isoformat(),
                                               "rejects": self._close_rejects, "detail": detail}
            await self.store.save(sess)
            if kept:
                # Never "close by hand" alone while our close still works: a hand close
                # beside it could close twice (review, B2a).
                await self._alert(
                    f"QQQ close ABANDONED after {self._close_rejects} rejections "
                    f"({detail}): no more re-prices today - the close {working[0]} at "
                    f"{working[1]:.2f} debit stays working until the bell and is booked if "
                    f"it fills; otherwise the spread is held to expiry and the after-close "
                    f"check classifies and books it. To close by hand, cancel "
                    f"{working[0]} first ({_acct()})")
            else:
                await self._alert(f"QQQ close ABANDONED after {self._close_rejects} "
                                  f"rejections ({detail}): no more re-attempts today - "
                                  f"holding to expiry, the after-close check classifies and "
                                  f"books it; close by hand if you want it flat")
        return False

    async def _book_broker_liquidation(self, sess: dict, s: str, l: str,
                                       ledger_open: int = 0) -> bool:
        """If Alpaca's own expiration risk close (origin "broker", broker_reason
        "options_expiration", from 15:45 ET for QQQ when the account can't carry
        assignment) flattened this spread, book the legs at Alpaca's per-leg fill
        prices. True when it handled the session: booked, or a fill without a price
        was alerted and left for hand booking (never closed unpriced). False when
        there is no (new) broker fill for these legs, so the caller's own path applies.

        Books at most what the ledger says Alpaca removed (``open_qty - ledger_open``)
        and never the same broker fill twice (``broker_liquidation.qty`` accumulates),
        so the app's own later close is never mistaken for a liquidation.

        If another writer (the expiry reconciler) has already moved the row out of a
        holding status, the in-memory copy is refreshed and nothing is booked or
        alerted: True ("handled elsewhere")."""
        if await self._taken_over(sess):
            return True
        data = sess["data"]
        open_qty = int(data.get("open_qty") or 0)
        if open_qty - max(0, ledger_open) < 1:
            return False
        try:
            fills = await self.broker.broker_expiration_fills({s, l})
        except ValueError as exc:
            if not str(sess.get("reason", "")).startswith(BROKER_LIQUIDATION):
                sess["status"] = "error"
                sess["reason"] = (f"{BROKER_LIQUIDATION}, but a fill has no price ({exc}); "
                                  f"book the exit by hand")
                await self.store.save(sess)
                await self._alert(f"QQQ spread {sess['session_date']} was {BROKER_LIQUIDATION} "
                                  f"but Alpaca's fill has no price ({exc}); the records are "
                                  f"left open - book the exit by hand")
            return True
        fs, fl = fills.get(s), fills.get(l)
        # Alpaca buys the short leg back (+) and sells the long leg (-).
        if not fs or not fl or fs["qty"] <= 0 or fl["qty"] >= 0:
            return False
        prior = data.get("broker_liquidation") or {}
        unbooked = min(int(fs["qty"]), -int(fl["qty"])) - int(prior.get("qty") or 0)
        qty = min(open_qty - max(0, ledger_open), unbooked)   # cap at the app's own
        if qty < 1 or fs.get("price") is None or fl.get("price") is None:
            return False
        remaining = open_qty - qty
        now = self.clock.now()
        # Alpaca's fills are cumulative across its sweeps (one qty-weighted average per
        # leg), so a later sweep's own price is backed out of the running totals.
        sp, lp = sweep_price(fs, prior, "short"), sweep_price(fl, prior, "long")
        booked = await self.store.close_leg_trades(
            data.get("trade_ids") or {}, {"sell": sp, "buy": lp}, now,
            remaining={"sell": remaining, "buy": remaining} if remaining else None,
            originals=data.setdefault("leg_quantity", {}),
            fee_per_contract=self.p.fees_per_contract)
        self._book_fill_fees(data, qty)               # Alpaca's liquidation is a fill too
        sess["realized_pnl"] = round((sess.get("realized_pnl") or 0.0) + booked, 2)
        debit = round(float(fs["price"]) - float(fl["price"]), 4)
        when = fs.get("filled_at") or fl.get("filled_at") or ""
        try:
            hhmm = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(L.ET).strftime("%H:%M")
        except ValueError:
            hhmm = "?"
        data["open_qty"] = remaining
        sweep_debit = round(sp - lp, 4)
        data["broker_liquidation"] = {"qty": int(prior.get("qty") or 0) + qty,
                                      "short_price": fs["price"],
                                      "long_price": fl["price"], "debit": debit,
                                      "short_qty": abs(int(fs["qty"])),
                                      "long_qty": abs(int(fl["qty"])),
                                      "short_notional": fs.get("notional"),
                                      "long_notional": fl.get("notional"),
                                      "filled_at": when,
                                      "order_ids": sorted(set(fs.get("order_ids", []) +
                                                              fl.get("order_ids", [])))}
        if remaining == 0:
            data["exit_debit"] = debit
            sess["status"] = "closed"
            sess["reason"] = (f"{BROKER_LIQUIDATION} at {hhmm} ET @ {debit:.2f} debit; "
                              f"P&L ${sess['realized_pnl']:+,.2f}")
        await self.store.save(sess)
        if booked == 0 and await self._save_refused(sess):
            # Expiry settled the row between our check and our save (its save wins and
            # ours is refused): nothing was booked here, so no "booked" alert.
            await self._log(f"QQQ spread {sess['session_date']}: Alpaca's liquidation was "
                            f"already booked by expiry; no alert", level="info")
            return True
        await self._alert(f"QQQ spread {sess['session_date']}: {qty} spread(s) "
                          f"{BROKER_LIQUIDATION} at {hhmm} ET @ {sweep_debit:.2f} debit "
                          f"(short {sp}, long {lp}); booked, P&L "
                          f"${sess['realized_pnl']:+,.2f}"
                          + (f"; {remaining} still open" if remaining else ""),
                          data["broker_liquidation"], info=True)
        return True

    async def _taken_over(self, sess: dict) -> bool:
        """True when the stored row has left a holding status since this in-memory copy
        was read (e.g. the expiry reconciler settled it). The copy is then refreshed
        in place, so callers see the stored status and stop."""
        stored = await self.store.get_session(self.key, sess["session_date"])
        if stored is None or stored["status"] in HOLDING or sess["status"] not in HOLDING:
            return False
        for k in ("status", "reason", "realized_pnl", "data"):
            sess[k] = stored[k]
        return True

    async def _save_refused(self, sess: dict) -> bool:
        """True when the stored row's status differs from what was just saved: the store
        refused our copy because another writer (expiry) already booked the row. The
        copy is refreshed in place."""
        stored = await self.store.get_session(self.key, sess["session_date"])
        if stored is None or stored["status"] == sess["status"]:
            return False
        for k in ("status", "reason", "realized_pnl", "data"):
            sess[k] = stored[k]
        return True

    async def _closed_outside(self, sess: dict, lsq: int, llq: int) -> None:
        """The account is flat in both legs while the app's own orders still show the
        spread open: it was closed by an order placed outside the app (untagged, so
        the ledger cannot see it). Stop - never resubmit - and alert once. The exit
        price is unknown here, so the leg records are left for booking by hand.
        Expiry: ``store.expiry_candidates`` returns every "error" row, but
        ``expiry.eligible`` only books an "error" row whose reason is the
        after-close or stale-leg reason, so this one is skipped (tested)."""
        if sess["status"] == "error" and str(sess.get("reason", "")).startswith(CLOSED_OUTSIDE):
            return
        sess["status"] = "error"
        sess["reason"] = (f"{CLOSED_OUTSIDE}: Alpaca shows both legs flat while the app's "
                          f"orders show short {lsq}/long {llq}; book the exit by hand")
        await self.store.save(sess)
        await self._alert(f"QQQ spread {sess['session_date']} was {CLOSED_OUTSIDE} "
                          f"({_acct()} shows both legs flat; the app's orders show "
                          f"short {lsq}/long {llq}). No close was sent; book the exit and "
                          f"its P&L by hand.")

    async def _settle_close(self, sess: dict, work: dict, label: str) -> str:
        async with _close_u_lock(self.key, sess["session_date"]):
            return await self._settle_close_locked(sess, work, label)

    async def _settle_close_locked(self, sess: dict, work: dict, label: str) -> str:
        # KNOWN GAP (a) - "Known gaps" in docs/qqq-close-hardening-table.md: a drop the
        # ledger shows for fills this work never read (they landed after its last poll) is
        # priced at last_limit here. hold_to_expiry OFF only; fixed by the FILL-activities
        # redesign, required before the 15:50 close runs with qty > 1.
        data = sess["data"]
        s, l = self._syms(sess)
        sq, lq = await self.broker.leg_quantities(s, l)
        legs = work.get("leg_prices") or {}
        net = work.get("fill_price")
        if net is None:
            net = work.get("last_limit")
        if net is None and not legs:
            return await self._close_unpriced(sess, sq, lq)
        if net is None:
            net = round(legs.get(s, 0.0) - legs.get(l, 0.0), 4)
        work_net, work_legs = net, dict(legs)          # the order's cumulative prices
        net, legs = self._unbooked_part_prices(data, work, net, legs)
        exit_prices = {"sell": legs.get(s, net), "buy": legs.get(l, 0.0 if s not in legs
                                                                 else max(0.0, legs[s] - net))}
        before = int(data.get("open_qty") or 0)
        now_open = min(sq, lq)
        if now_open < before:
            def apply(booked: float) -> None:
                self._book_fill_fees(data, before - now_open)
                sess["realized_pnl"] = round((sess.get("realized_pnl") or 0.0) + booked, 2)
                data["open_qty"] = now_open
                # PR B: the close orders whose fills this booked - the resolver never
                # books them again (a work record's fill price alone is no proof).
                done = _booked_map(data)
                pxs = data.setdefault("close_booked_px", {})
                fb = work.get("filled_by") or {}
                for oid in ids:
                    n = int(fb.get(oid) or 0)
                    if n > int(done.get(oid) or 0):
                        px = (work.get("filled_px") or {}).get(oid)
                        if px is None and len(fb) == 1:   # one order: the work's own prices
                            px = {"net": work_net, "legs": work_legs}
                        if px is not None:
                            pxs[oid] = px                 # its cumulative average now
                    # KNOWN GAP (c), hold_to_expiry OFF, >= 3 lots: on a ledger that lags
                    # filled_qty this records more than the drop actually booked, so the
                    # last contract is later priced at the cumulative average. Fixed by the
                    # FILL-activities redesign (required before qty > 1 with hold OFF).
                    done[oid] = max(int(done.get(oid) or 0), n)
                if sq == 0 and lq == 0:
                    # Flat: the day is closed in the SAME transaction as its booking - a
                    # cancel or crash can't leave it "closing" with the P&L already booked.
                    data["exit_debit"] = net
                    sess["status"] = "closed"
                    sess["reason"] = (f"closed at the {label} @ {net:.2f} debit; "
                                      f"P&L ${sess['realized_pnl'] or 0:+,.2f}")
            ids = [str(o) for o in [*(work.get("order_ids") or []), work.get("working_order_id")]
                   if o]
            args = (data.get("trade_ids") or {}, exit_prices, self.clock.now())
            kw = dict(remaining={"sell": sq, "buy": lq} if (sq or lq) else None,
                      originals=data.setdefault("leg_quantity", {}),
                      fee_per_contract=self.p.fees_per_contract)
            if hasattr(self.store, "close_legs_and_save"):
                # The leg rows and the session's booking in ONE transaction (CODE
                # REVIEWER): never the legs booked and the session not. Refused when the
                # stored row is expiry-booked, or its open_qty is no longer this copy's
                # "before" (another path booked this drop): the caller then takes the
                # stored booking.
                if await self.store.close_legs_and_save(sess, *args, apply,
                                                        expected_open=before, **kw) is None:
                    _refresh_in_place(sess, await self.store.get_session(
                        self.key, sess["session_date"]))
                    return sess.get("status") or "stale"
            else:
                apply(await self.store.close_leg_trades(*args, **kw))
        if sq == 0 and lq == 0:
            data["exit_debit"] = net
            sess["status"] = "closed"
            sess["reason"] = (f"closed at the {label} @ {net:.2f} debit; "
                              f"P&L ${sess['realized_pnl'] or 0:+,.2f}")
            await self.store.save(sess)
            await self._log(f"QQQ spread closed ({label}) @ {net:.2f} debit, "
                            f"P&L ${sess['realized_pnl'] or 0:+,.2f} ({_acct()})",
                            category="trade")
            return "closed"
        sess["status"] = "closing" if work.get("working_order_id") else "open"
        await self.store.save(sess)
        return work.get("status", "unfilled")

    @staticmethod
    def _found_close(data: dict, o: dict | None) -> dict:
        """A close order found filled (not the one in data.closes): settle at its own
        fill prices, recorded so the expiry evidence sees its id."""
        oid = str((o or {}).get("id") or "")
        rec = {"stage": "final", "status": "filled_found", "filled": filled_qty(o),
               "order_ids": [oid] if oid else [], "fill_price": net_fill_price(o, False),
               "leg_prices": leg_fill_prices(o), "last_limit": None,
               "filled_by": {oid: filled_qty(o)} if oid else {},
               "filled_px": ({oid: {"net": net_fill_price(o, False),
                                    "legs": leg_fill_prices(o)}} if oid else {})}
        data.setdefault("closes", []).append(rec)
        return rec

    async def _close_unpriced(self, sess: dict, sq: int, lq: int) -> str:
        """The ledger dropped but no price is known for the close that did it: never
        raise (a crash loop) - alert once and leave the day for booking by hand."""
        data = sess["data"]
        if not data.get("close_unpriced_alerted"):
            data["close_unpriced_alerted"] = True
            await self.store.save(sess)
            await self._alert(f"QQQ spread {sess['session_date']}: the app's position dropped "
                              f"(now short {sq}, long {lq}) after a close was sent, but no "
                              f"fill price is known - book it by hand ({_acct()})")
        if sq == 0 and lq == 0:
            await self.store.close_leg_trades_unpriced(data.get("trade_ids") or {},
                                                       self.clock.now())
            data["open_qty"] = 0
            sess["status"], sess["reason"] = "error", ("closed, but the close's fill price "
                                                       "is unknown - book the P&L by hand")
        await self.store.save(sess)
        return "unpriced"

    async def _mark_flat(self, sess: dict, reason: str) -> None:
        """Broker shows nothing open (e.g. the kill switch flattened it). Close the
        leg records without a price; the realized P&L stays unknown."""
        await self.store.close_leg_trades_unpriced(sess["data"].get("trade_ids") or {},
                                                   self.clock.now())
        sess["status"], sess["reason"] = "closed", reason
        sess["data"]["open_qty"] = 0
        await self.store.save(sess)
        await self._log(f"QQQ spread {sess['session_date']}: {reason}", level="warning")

    async def _watch_after_deadline(self, plan: L.SessionPlan, sess: dict) -> None:
        """After 15:55 with a close still working: watch for its fill until the bell.
        A transient network error is retried quietly (see TRANSIENT_ERRORS)."""
        now = self.clock.now()
        if now >= plan.close + timedelta(minutes=4):
            await self._after_close(plan)
            return
        await self._check_pin_risk(plan, sess, now)
        try:
            await self._watch_once(plan, sess, now)
        except TRANSIENT_ERRORS as exc:
            await self._watch_transient(plan, exc)
            return
        await self._watch_recovered()

    async def _watch_transient(self, plan: L.SessionPlan, exc: Exception) -> None:
        now = self.clock.now()
        if self._watch_fail_since is None:
            self._watch_fail_since, self._watch_fails = now, 0
        self._watch_fails += 1
        delay = WATCH_BACKOFF[min(self._watch_fails, len(WATCH_BACKOFF)) - 1]
        down = (now - self._watch_fail_since).total_seconds()
        await self._log(f"QQQ watcher: Alpaca read failed ({type(exc).__name__}); retry "
                        f"{self._watch_fails} in {delay:.0f} s", level="info")
        if not self._watch_alerted and (down >= WATCH_ALERT_AFTER or now >= plan.close):
            self._watch_alerted = True
            await self._alert(f"QQQ watcher cannot reach Alpaca for {down / 60:.1f} min "
                              f"({type(exc).__name__}): the spread may still be open and its "
                              f"close is unconfirmed - check the {_acct()} account")
        await self.clock.sleep(delay)

    async def _watch_recovered(self) -> None:
        if self._watch_fail_since is not None:
            await self._log(f"QQQ watcher reached Alpaca again after {self._watch_fails} "
                            f"failed read(s)", level="info")
        self._watch_fail_since, self._watch_fails, self._watch_alerted = None, 0, False

    def _pin_windows(self, plan: L.SessionPlan) -> list[tuple[str, datetime, datetime]]:
        """(label, start, end): 15:55 until 15:59, then 15:59 until the bell."""
        last = plan.close - timedelta(seconds=60)
        return [(f"{plan.close_deadline:%H:%M}", plan.close_deadline, last),
                (f"{last:%H:%M}", last, plan.close)]

    async def _check_pin_risk(self, plan: L.SessionPlan, sess: dict, now: datetime) -> None:
        """Alert once per window (15:55, 15:59) while legs are open and QQQ trades
        strictly BETWEEN the strikes: the only case that can leave shares overnight
        (one leg exercised, the other expiring worthless)."""
        data = sess["data"]
        qty = int(data.get("open_qty") or 0)
        sig = data.get("signal") or {}
        if qty < 1 or sig.get("short_strike") is None or sig.get("long_strike") is None:
            return
        lo, hi = sorted((float(sig["short_strike"]), float(sig["long_strike"])))
        done = data.get("pin_alerts") or {}
        for label, start, end in self._pin_windows(plan):
            key = (plan.day.isoformat(), label)
            if not start <= now < end or key in self._pin_alerted or label in done:
                continue
            price = await self.feed.spot()
            if price is None:
                logger.warning("QQQ pin check %s: no fresh QQQ price", label)
                continue
            if not lo < price < hi:
                continue
            self._pin_alerted.add(key)      # in memory first: never alert twice
            info = {"checkpoint": label, "qqq": price, "short_strike": sig["short_strike"],
                    "long_strike": sig["long_strike"], "qty": qty,
                    "short_symbol": sig.get("short_symbol"), "long_symbol": sig.get("long_symbol")}
            await self._alert(f"QQQ PIN RISK at {label} ET: QQQ {price:.2f} is between the "
                              f"{sig['short_strike']:g}/{sig['long_strike']:g} strikes with "
                              f"{qty} spread(s) still open - one leg may be exercised and "
                              f"leave shares overnight ({_acct()})", info)
            data.setdefault("pin_alerts", {})[label] = {"at": now.isoformat(), "qqq": price}
            try:
                await self.store.save(sess)
            except Exception:  # noqa: BLE001 - e.g. the store refuses a settled row
                logger.warning("QQQ pin alert flag not saved (%s); the in-memory flag "
                               "still prevents a repeat", label, exc_info=True)

    async def _watch_once(self, plan: L.SessionPlan, sess: dict, now: datetime) -> None:
        if sess["status"] not in HOLDING:
            return                 # booked closed (e.g. by the resolver): nothing to watch
        s, l = self._syms(sess)
        sq, lq = await self.broker.leg_quantities(s, l)
        if min(sq, lq) < int(sess["data"].get("open_qty") or 0) or (sq == 0 and lq == 0):
            # Alpaca's own expiration risk close (the ledger counts it): book ITS part at
            # Alpaca's fill prices first, never at the runner's last limit ...
            if await self._book_broker_liquidation(sess, s, l, ledger_open=min(sq, lq)):
                if sess["status"] not in HOLDING:
                    return                       # fully booked, or unpriced: alerted
                if min(sq, lq) >= int(sess["data"].get("open_qty") or 0):
                    return                       # the whole ledger drop was Alpaca's
            # ... then settle the app's OWN close fill for whatever drop remains: a close
            # in close_unsettled is resolved and booked at its own fill first (C10).
            if sess["data"].get("close_unsettled"):
                state, _ = await self._resolve_close_unsettled(sess)
                if state == "done" or sess["status"] not in HOLDING:
                    return
                if state == "unknown":
                    await self.clock.sleep(self.p.reprice_seconds)   # never spin (C9)
                    return
            work = (sess["data"].get("closes") or [{}])[-1]
            oid = work.get("working_order_id")
            blocked = sess["data"].get("close_blocked")
            if isinstance(blocked, dict) and blocked.get("id"):
                # The close whose cancel wasn't confirmed filled: book IT, at its prices.
                o = await self.broker.get_order(blocked["id"])
                if filled_qty(o) > 0:
                    sess["data"].pop("close_blocked", None)
                    await self._settle_close(sess, self._found_close(sess["data"], o), "final")
                    return
            if not sess["data"].get("closes"):
                # No close was ever sent (nor blocked): a one-sided drop is a residual
                # leg, not a close fill - _close alerted it; wait, never spin (C9).
                await self.clock.sleep(self.p.reprice_seconds)
                return
            if not oid and work.get("status") in ("unknown_state", "not_landed"):
                # No close of ours is known to have filled: never price this drop at the
                # last limit (C6, C10) - alert and leave it for booking by hand.
                await self._close_unpriced(sess, sq, lq)
                await self.clock.sleep(self.p.reprice_seconds)
                return
            o = await self.broker.get_order(oid) if oid else None
            result = await self._settle_close(sess, {
                **work, "fill_price": net_fill_price(o, False), "leg_prices": leg_fill_prices(o),
                "filled_by": {**(work.get("filled_by") or {}),
                              **({str(oid): filled_qty(o)} if oid and o else {})},
                "filled_px": {**(work.get("filled_px") or {}),
                              **({str(oid): {"net": net_fill_price(o, False),
                                             "legs": leg_fill_prices(o)}} if oid and o else {})}},
                "final")
            if result == "unpriced":
                await self.clock.sleep(self.p.reprice_seconds)   # never spin (C9)
            return
        if (min(sq, lq) > 0 and now < plan.close - timedelta(seconds=30)
                and self._close_rejects < CLOSE_MAX_REJECTS
                and (self._close_retry_at is None or now >= self._close_retry_at)):
            # The 15:55 last resort (user decision 2026-12-08): close at the takeable
            # debit, capped at the width. First pass: replace the resting mid-rule close.
            # Later passes: resend when nothing is working (the last attempt was
            # rejected or failed), or re-price when the takeable limit has moved.
            working = await self.broker.working_orders({s, l})
            if not working and any(m.get("state") == "resting"
                                   for m in sess["data"].get("close_unsettled") or []):
                # The listing can lag: a close in close_unsettled is read again (never a
                # stale "resting" - one cancelled outside the runner must not block a
                # re-send); still working -> it counts.
                state, resting = await self._resolve_close_unsettled(sess)
                if sess["status"] not in HOLDING:
                    return
                working = [{"id": rid} for rid in resting]
            sent_before = len(sess["data"].get("closes") or [])
            first = not sess["data"].get("last_resort")
            if sess["data"].get("close_blocked"):
                # A working close whose cancel wasn't confirmed: retry that cancel (and,
                # once confirmed, the close) - never a second close beside it (C11).
                if now < plan.close_deadline:
                    await self._close(plan, sess, deadline=plan.close_deadline,
                                      cancel_at_deadline=False)
                else:
                    await self._last_resort(plan, sess, now)
            elif now < plan.close_deadline:
                # Before 15:55 there is no last resort (C12): the 15:50 close works on at
                # the mid rule. Only a close that ended (rejected) with nothing working is
                # re-attempted, after its back-off, at the mid rule.
                if not working:
                    await self._log("QQQ spread still open with no working close; "
                                    "re-attempting", level="warning")
                    await self._close(plan, sess, deadline=plan.close_deadline,
                                      cancel_at_deadline=False)
            elif first and working and not await self._last_resort_moved(plan, sess):
                # Already resting at the takeable limit (e.g. deep ITM: both at the cap).
                sess["data"]["last_resort"] = {"at": now.isoformat(), "kept_resting": True}
                await self._note_held_to_expiry(plan, sess)
                await self.store.save(sess)
            elif first or not working or await self._last_resort_moved(plan, sess):
                if not first and not working:
                    await self._log("QQQ spread still open after 15:55 with no working "
                                    "close; re-attempting", level="warning")
                await self._last_resort(plan, sess, now)
            closes = sess["data"].get("closes") or []
            if len(closes) != sent_before and closes[-1].get("status") not in (
                    "rate_limited", "not_landed"):
                return                           # a close was sent: the next pass checks it
            # A close refused for a rate limit, or one that never landed, leaves nothing
            # working: wait like any other pass before the next attempt - never spin (C9).
            # Nothing was sent (a residual leg, an unconfirmed cancel, a backoff): wait
            # before the next pass - never spin (C9).
        await self.clock.sleep(self.p.reprice_seconds)

    async def _both_itm(self, sess: dict) -> bool | None:
        """Both legs in the money at the current QQQ price (None when no fresh price):
        puts when QQQ is below both strikes, calls when above both."""
        sig = sess["data"].get("signal") or {}
        lo, hi = sorted((float(sig["short_strike"]), float(sig["long_strike"])))
        spot = await self.feed.spot()
        if spot is None:
            return None
        return spot < lo if sig.get("right") == "P" else spot > hi

    async def _note_held_to_expiry(self, plan: L.SessionPlan, sess: dict, *,
                                   at_close: bool = False) -> dict | None:
        """At the 15:55 last resort: an order resting at the $1.00 width cap with both
        legs ITM can't fill (the spread is worth its full width), so the spread is held
        to expiry at max loss - the same as a $1.00 close. Records it once for the
        dashboard and logs it plainly; no price or order changes. ``at_close`` (16:04,
        _after_close): the caller already checked the real state (legs open at the
        broker, both ITM), so no cap condition applies - 12-16's close toggled
        1.00/0.91/1.00 after a 15:55 re-price and was never noted. Returns the note."""
        data = sess["data"]
        if data.get("held_to_expiry"):
            return data["held_to_expiry"]
        width = abs(data["signal"]["long_strike"] - data["signal"]["short_strike"])
        last = (data.get("closes") or [{}])[-1].get("last_limit")
        if not at_close and (last is None or last < round(width, 2) - 1e-9
                             or not await self._both_itm(sess)):
            return None
        qty = int(data.get("open_qty") or 0)
        credit = float(data.get("filled_credit") or 0.0)
        fees = float(data.get("fees") or 0.0)
        expected = round((credit - width) * qty * 100 - fees, 2)
        nxt = L.next_session_day(plan.day)
        data["held_to_expiry"] = {
            "at": self.clock.now().isoformat(), "reason": HELD_REASON,
            "expected_pnl": expected, "settles": "awaiting broker exercise/assignment",
            "settles_on": nxt.isoformat() if nxt else None}
        where = ("still open after the close with both legs ITM" if at_close
                 else f"resting at the ${width:.2f} cap")
        await self._log(f"QQQ spread deep ITM, {where}; expiry = max loss (expected "
                        f"${expected:+,.2f} for {qty} spreads, awaiting broker "
                        f"exercise/assignment)", level="info")
        return data["held_to_expiry"]

    async def _held_at_close(self, sess: dict) -> bool:
        """The real state after the close: the WHOLE spread is still open - the app's
        ledger and the Alpaca account both hold exactly the session's open quantity on
        each leg (short == long == open_qty > 0) - and both legs are ITM, so it is worth
        its full width and expires at max loss, however the last close limit was priced.
        Anything else - a partial or mismatched leg (a late partial close or sweep not yet
        settled, or a restart that skipped the watcher), an account that disagrees (an
        untagged manual close), a read that fails, a stale spot - is not held: the old
        path alerts."""
        if not await self._both_itm(sess):
            return False
        want = int(sess["data"].get("open_qty") or 0)
        if want <= 0:
            return False
        s, l = self._syms(sess)
        try:
            ledger = await self.broker.leg_quantities(s, l)
            account = await self.broker.account_leg_quantities(s, l)
        except Exception:  # noqa: BLE001 - unknown state: never claim it is held
            logger.exception("QQQ after-close leg read failed")
            return False
        return tuple(ledger) == (want, want) and tuple(account) == (want, want)

    async def _last_resort_moved(self, plan: L.SessionPlan, sess: dict) -> bool:
        """True when the takeable limit now differs by a cent or more from the resting
        last-resort order's limit."""
        data = sess["data"]
        s, l = self._syms(sess)
        width = abs(data["signal"]["long_strike"] - data["signal"]["short_strike"])
        q = await self.feed.option_quotes([s, l], plan.day)
        new = self._last_resort_price(q, s, l, width)
        last = (data.get("closes") or [{}])[-1].get("last_limit")
        return new is not None and last is not None and round(new["limit"], 2) != round(last, 2)

    async def _last_resort(self, plan: L.SessionPlan, sess: dict, now: datetime) -> None:
        """Still open at 15:55: replace the resting mid-rule close with one at the
        takeable debit, capped at the width (user decision 2026-12-08). The resting
        order is cancelled and confirmed first and any fill it got is settled at its
        own prices; a cancel that isn't confirmed sends nothing (next pass retries)."""
        data = sess["data"]
        if data.get("close_unsettled"):
            state, _ = await self._resolve_close_unsettled(sess)
            if state != "ok" or sess["status"] not in HOLDING:
                return            # booked, or an unknown close: keep the known one (I3)
        work = (data.get("closes") or [{}])[-1]
        oid = work.get("working_order_id")
        old_limit = work.get("last_limit")
        if oid:
            # C7b: every pre-send check BEFORE the resting close is cancelled - the cap and
            # back-off, and the ledger and account reads (a failed read raises here, with the
            # resting close untouched).
            if not self._close_may_cancel():
                return
            s, l = self._syms(sess)
            pre_ledger = await self.broker.leg_quantities(s, l)
            pre_acct = await self.broker.account_leg_quantities(s, l)
            pre_listed = await self.broker.working_orders({s, l})
            final = await self.broker.cancel_confirmed(oid)
            if final is None or order_status(final) not in TERMINAL_UNFILLED | {"filled"}:
                return
            work.pop("working_order_id", None)
            if not filled_qty(final):
                # Confirmed terminal and unfilled: out of U now (as the re-price path
                # does), so _close never reads it again before the send (C7b).
                await self._close_track(sess, {"id": oid, "gone": True})
            # (A flat account is never believed from one read - _close confirms it.)
            pre_read = ((*pre_ledger, pre_acct, pre_listed, oid) if not filled_qty(final)
                        and tuple(pre_acct or ()) != (0, 0) else None)
            if filled_qty(final) > 0:
                await self._settle_close(sess, {
                    **work, "fill_price": net_fill_price(final, False),
                    "leg_prices": leg_fill_prices(final),
                    "filled_by": {**(work.get("filled_by") or {}), str(oid): filled_qty(final)},
                    "filled_px": {**(work.get("filled_px") or {}),
                                  str(oid): {"net": net_fill_price(final, False),
                                             "legs": leg_fill_prices(final)}}},
                    "final")
                if sess["status"] not in HOLDING:
                    return
        if not data.get("last_resort"):
            data["last_resort"] = {"at": now.isoformat()}
            await self._log("QQQ spread still open at 15:55: closing at the takeable "
                            "price, capped at the width", level="warning")
        # The quick tries only, then the order is left working: the watcher keeps
        # running (pin alerts, Alpaca's liquidation booking) and re-prices it.
        # A 429 burst is ridden out by the watcher's next passes: a rate-limited send is
        # never counted toward the cap (C7c) - the window itself stays quick, so the
        # last resort keeps re-pricing with the takeable price.
        quick = self.p.quick_seconds * max(1, self.p.quick_tries) + 1
        await self._close(plan, sess,
                          deadline=min(plan.close - timedelta(seconds=20),
                                       self.clock.now() + timedelta(seconds=quick)),
                          cancel_at_deadline=False,
                          fallback_limit=old_limit if oid else None,
                          pre_read=pre_read if oid else None)

    async def _after_close(self, plan: L.SessionPlan | None) -> None:
        """Once the session is over, a day still holding is an incident."""
        if plan is None:
            return
        sess = await self.store.get_session(self.key, plan.day)
        if sess and sess["status"] == "entering":
            # R9/R9b: every DAY order is terminal now. Settle from the lookups and the
            # ledger; a day that held contracts goes on to the checks below. An Alpaca
            # outage is retried quietly (I10), never a "step failed" every pass.
            try:
                await self._entering_after_close(sess)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                day = str(plan.day)
                last = self._after_close_logged.get(day)
                if last is None or (self.clock.now() - last).total_seconds() >= 60:
                    self._after_close_logged[day] = self.clock.now()     # once a minute
                    await self._log(f"QQQ after-close entry check failed "
                                    f"({type(exc).__name__}); retrying", level="info")
                since = self._u_fail_since.setdefault(day, self.clock.now())
                if ((self.clock.now() - since).total_seconds() >= WATCH_ALERT_AFTER
                        and day not in self._u_fail_alerted):
                    self._u_fail_alerted.add(day)
                    await self._alert(f"QQQ spread {plan.day}: the after-close entry check "
                                      f"cannot reach Alpaca - check the account")
                if not self._one_shot:
                    await self.clock.sleep(self.p.reprice_seconds)
                return False
        if sess and sess["data"].get("close_unsettled"):
            # Every DAY order is terminal now: a close in close_unsettled is resolved
            # (a fill booked at its own prices); one still unknown is alerted once.
            day = str(plan.day)
            err: Exception | None = None
            state = None
            try:      # the resolver takes the day's lock and the stored booking itself
                state, _ = await self._resolve_close_unsettled(sess)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - retried below, never a verdict
                err = exc
            lag = any(m.get("state") == "filled_unbooked"
                      for m in sess["data"].get("close_unsettled") or [])
            if err is not None or lag:
                # A close filled (or may have) but can't be booked yet - the ledger can't be
                # read, or doesn't count the fill yet: retry, never the "still open" verdict.
                # Bounded like the entering branch: a log once a minute, one alert after
                # WATCH_ALERT_AFTER (CODE REVIEWER on #188).
                now = self.clock.now()
                why = (f"the ledger can't be read ({type(err).__name__})" if err is not None
                       else "the ledger doesn't count its fill yet")
                last = self._after_close_logged.get("close_u:" + day)
                if last is None or (now - last).total_seconds() >= 60:
                    self._after_close_logged["close_u:" + day] = now
                    await self._log(f"QQQ after-close close booking waits: {why}; retrying",
                                    level="warning")
                since = self._close_u_fail_since.setdefault(day, now)
                if ((now - since).total_seconds() >= WATCH_ALERT_AFTER
                        and day not in self._close_u_fail_alerted):
                    self._close_u_fail_alerted.add(day)
                    await self._alert(f"QQQ spread {plan.day}: a close order can't be booked "
                                      f"after the close - {why}; retrying, check the "
                                      f"{_acct()} account")
                if not self._one_shot:
                    await self.clock.sleep(self.p.reprice_seconds)
                return False
            self._close_u_fail_since.pop(day, None)
            if state == "done" or sess["status"] not in HOLDING:
                return
            if (sess["data"].get("close_unsettled")
                    and not sess["data"].get("close_u_after_alerted")):
                sess["data"]["close_u_after_alerted"] = True
                await self.store.save(sess)
                await self._alert(f"QQQ spread {sess['session_date']}: close order(s) "
                                  f"{', '.join(m.get('id') or 'ref ' + str(m.get('ref')) for m in sess['data']['close_unsettled'])} "
                                  f"still unresolved after the close - check the {_acct()} account")
        if sess and self._unsettled(sess) and not sess["data"].get("u_close_alerted"):
            sess["data"]["u_close_alerted"] = True              # I7 at 16:00
            await self.store.save(sess)
            await self._alert(f"QQQ spread {sess['session_date']}: entry order(s) "
                              f"{self._u_names(sess)} still unresolved after the close - "
                              f"check the {_acct()} account")
        if (sess and sess["status"] in HOLDING
                and (self.p.hold_to_expiry or sess["data"].get("close_abandoned"))
                and not sess["data"].get("after_close_alerted")):
            try:
                async with _classify_lock():
                    # One classification at a time in this process: the kill's one-shot
                    # and a restarted worker can both reach 16:04 (e.g. both waiting on
                    # the 15:59 bar) - the second sees the first's result.
                    if await self._taken_over(sess):
                        return
                    done = await self._classify_hold(plan, sess)
            except asyncio.CancelledError:
                raise
            except _RetryLater:
                if not self._one_shot:
                    await self.clock.sleep(self.p.reprice_seconds)   # the 15:59 bar may come
                return False
            except Exception as exc:  # noqa: BLE001 - a read failed: retry, never an error
                since = self._classify_fail_since.setdefault(str(plan.day), self.clock.now())
                if self.clock.now() - since < timedelta(hours=2):
                    logger.warning("QQQ 16:04 classification read failed: %r", exc)
                    if not self._one_shot:
                        await self._hold_transient(plan, exc)
                    return False
                done = False          # two hours of failures: the error path alerts
            self._classify_fail_since.pop(str(plan.day), None)
            await self._watch_recovered()
            sess["data"]["after_close_alerted"] = True
            if done:
                await self.store.save(sess)
                return
            sess["status"], sess["reason"] = "error", "position still open after the close"
            await self.store.save(sess)
            await self._alert(f"QQQ spread still open after the close ({_acct()}): it "
                              "expires/settles at the broker - check the account")
            return
        if sess and sess["status"] in HOLDING and not sess["data"].get("after_close_alerted"):
            sess["data"]["after_close_alerted"] = True
            # Decided by the state at 16:04 (legs open at the broker, both ITM), not by
            # the 15:55 note alone: a day re-priced at 15:55 is noted here.
            held = (await self._note_held_to_expiry(plan, sess, at_close=True)
                    if await self._held_at_close(sess) else None)
            if held:
                # Knowingly held to expiry (legs open after the close, both ITM): not an
                # error. The max loss is booked now as a PROVISIONAL realized P&L (the
                # leg records stay open); the expiry reconciler replaces it with the
                # broker's actual outcome ("settled") the next morning.
                sess["status"], sess["reason"] = EXPIRY_PENDING, HELD_REASON
                figure = await self._book_provisional(sess)
                await self.store.save(sess)
                what = (f"provisional P&L ${figure:+,.2f} booked" if figure is not None
                        else f"expected ${held['expected_pnl']:+,.2f}")
                await self._alert(f"QQQ spread held to expiry at max loss: {what}, awaiting "
                                  f"broker exercise/assignment (still open after the close "
                                  f"with both legs ITM)", held, info=True)
                return
            sess["status"], sess["reason"] = "error", "position still open after the close"
            await self.store.save(sess)
            await self._alert(f"QQQ spread still open after the close ({_acct()}): it "
                              "expires/settles at the broker - check the account")

    # ------------------------------------------------------------------ hold to expiry
    # ADR-0022: no close order; a watch-only pass from 15:44 books Alpaca's own
    # liquidation and keeps the pin alerts; at 16:04 the day is classified from the
    # 15:59 close (otm / itm / pin) and ends expiry_pending with a provisional figure.
    async def _watch_hold(self, plan: L.SessionPlan, sess: dict) -> None:
        now = self.clock.now()
        if now >= plan.close + timedelta(minutes=4):
            await self._after_close(plan)
            return
        await self._check_pin_risk(plan, sess, now)
        try:
            s, l = self._syms(sess)
            sq, lq = await self.broker.leg_quantities(s, l)
            if min(sq, lq) < int(sess["data"].get("open_qty") or 0):
                # Alpaca's expiration risk close (the ledger counts it): book it at
                # Alpaca's prices as it happens (H3/H4). A one-leg close is left to
                # the reconciler (H5).
                await self._book_broker_liquidation(sess, s, l, ledger_open=min(sq, lq))
        except TRANSIENT_ERRORS as exc:
            await self._hold_transient(plan, exc)
            return
        await self._watch_recovered()
        if sess["status"] in HOLDING:
            await self._sleep_until(min(plan.close + timedelta(minutes=4),
                                        self.clock.now() + timedelta(
                                            seconds=self.p.reprice_seconds)))

    async def classify_once(self, day: date) -> str:
        """ADR-0022: the 16:04 classification as a single call, for a caller without a
        running worker (the kill switch pressed 16:00-16:04 stops it). No retry sleeps:
        returns "too_early" (before 16:04), "retry" (a read failed or the 15:59 bar isn't
        there yet - call again later), "no_session", or the day's status afterwards
        (e.g. "expiry_pending", "closed", "error"). Idempotent: a day already
        classified is left as it is."""
        plan = self.plan(day)
        if plan is None:
            return "no_session"
        if self.clock.now() < plan.close + timedelta(minutes=4):
            return "too_early"
        self._one_shot = True
        try:
            if await self._after_close(plan) is False:
                return "retry"
        finally:
            self._one_shot = False
        sess = await self.store.get_session(self.key, plan.day)
        return sess["status"] if sess else "no_session"

    async def after_kill_reconcile(self, day: date) -> list[str]:
        """K1 (PR B): after the kill switch's flatten (dashboard.kill_switch, ADR-0017's
        kill hook), reconcile this day's QQQ session; the worker was cancelled. Acts only
        on the day's OWN close orders (tagged, in close_unsettled): one still working is
        cancel-confirmed, one that filled is booked at its own fill. Before the bell it
        re-reads the ledger: anything the app still holds is a problem (after the bell a
        held spread is the hold-to-expiry case, not a leftover). Returns what it could not
        resolve, as plain text; [] when clean. No new orders."""
        async with _close_u_lock(self.key, day):
            return await self._after_kill_reconcile(day)

    async def _after_kill_reconcile(self, day: date) -> list[str]:
        sess = await self.store.get_session(self.key, day)      # read inside the lock
        if not sess or not (sess.get("data") or {}).get("signal"):
            return []
        data = sess["data"]
        problems: list[str] = []
        if data.get("close_unsettled"):
            for m in data["close_unsettled"]:
                m.pop("next", None)                       # look every one up now
            state, resting = await self._resolve_close_unsettled(sess)
            for rid in resting:
                final = await self.broker.cancel_confirmed(rid)
                if final is None or order_status(final) not in TERMINAL_UNFILLED | {"filled"}:
                    problems.append(f"QQQ close order {rid} is still working after the kill "
                                    f"(its cancel is not confirmed)")
            if resting:
                await self._resolve_close_unsettled(sess)  # a fill is booked at its price
            for m in sess["data"].get("close_unsettled") or []:
                if m.get("state") == "unknown":
                    problems.append(f"QQQ close order {m.get('id') or 'ref ' + str(m.get('ref'))} "
                                    f"state unknown after the kill (the lookup failed)")
        plan = self.plan(day)
        if plan is not None and self.clock.now() < plan.close and sess["status"] != "skipped":
            s, l = self._syms(sess)
            sq, lq = await self.broker.leg_quantities(s, l)
            if sq or lq:
                # Contract with BACKEND's kill_followup (QUIET_MARKER) and FRONTEND: ONLY
                # this line says "still holds" (its alert waits for the +60 s pass, as the
                # flatten may still be filling); no close line may contain those words.
                problems.append(f"QQQ spread {day}: the app's ledger still holds short {sq} / "
                                f"long {lq} after the kill's flatten")
        return problems

    async def _hold_transient(self, plan: L.SessionPlan, exc: Exception | None) -> None:
        """A failed Alpaca read while holding (the watch, or the 16:04 step): back off and
        retry quietly; one alert only after WATCH_ALERT_AFTER of failures - never at once
        at the bell, as no close order is waiting on it (H2)."""
        now = self.clock.now()
        if self._watch_fail_since is None:
            self._watch_fail_since, self._watch_fails = now, 0
        self._watch_fails += 1
        delay = WATCH_BACKOFF[min(self._watch_fails, len(WATCH_BACKOFF)) - 1]
        down = (now - self._watch_fail_since).total_seconds()
        await self._log(f"QQQ hold watch: Alpaca read failed ({type(exc).__name__ if exc else 'unknown'}); "
                        f"retry {self._watch_fails} in {delay:.0f} s", level="info")
        if not self._watch_alerted and down >= WATCH_ALERT_AFTER:
            self._watch_alerted = True
            await self._alert(f"QQQ cannot reach Alpaca for {down / 60:.1f} min while holding "
                              f"the spread to expiry: Alpaca's liquidation booking and the "
                              f"16:04 classification wait for it - check the {_acct()} account")
        await self.clock.sleep(delay)

    async def _close_price_at(self, plan: L.SessionPlan) -> tuple[float | None, str]:
        """QQQ at the regular-session close: the close of the minute bar that starts a
        minute before the bell (15:59, or 12:59 on a half day) - final by 16:04 and the
        last regular-session trade. Spot is only a logged fallback."""
        start = plan.close - timedelta(minutes=1)
        try:
            bars = await self.feed.minute_bars(start, plan.close) or []
        except Exception:  # noqa: BLE001 - the fallback below
            logger.exception("QQQ 15:59 bar read failed")
            bars = []
        want = int(start.timestamp() * 1000)
        bar = next((b for b in bars if int(b.get("time") or 0) == want), None)
        if bar is not None and bar.get("close") is not None:
            return float(bar["close"]), f"the {start:%H:%M} close"
        try:
            spot = await self.feed.spot()
        except Exception:  # noqa: BLE001
            spot = None
        return (float(spot), "spot (fallback)") if spot is not None else (None, "none")

    def _hold_kind(self, sess: dict, price: float | None) -> str:
        """otm / itm / pin from the close price (ADR-0022 §2): a pin when the price is
        between the strikes or within pin_band of either; unknown counts as a pin."""
        if price is None:
            return "pin"
        sig = sess["data"]["signal"]
        lo, hi = sorted((float(sig["short_strike"]), float(sig["long_strike"])))
        band = float(self.p.pin_band)
        if lo < price < hi or abs(price - lo) <= band or abs(price - hi) <= band:
            return "pin"
        itm = price < lo if sig.get("right") == "P" else price > hi
        return "itm" if itm else "otm"

    def _long_itm(self, sess: dict, price: float | None) -> bool:
        """The LONG leg in the money (or unknown) at the close: it would be exercised."""
        if price is None:
            return True
        sig = sess["data"]["signal"]
        k = float(sig["long_strike"])
        return price < k + self.p.pin_band if sig.get("right") == "P" else price > k - self.p.pin_band

    async def _late_broker_close(self, plan: L.SessionPlan, sess: dict, s: str, l: str) -> bool:
        """§10D: the account no longer shows the contracts while the ledger holds them.
        Alpaca liquidation fills on these legs since the watch start are a late broker
        close: book it. True when booked."""
        try:
            fills = await self.broker.broker_expiration_fills({s, l})
        except ValueError:
            # A fill without a price: _book_broker_liquidation alerts and leaves it for
            # booking by hand (never a provisional figure over a real liquidation).
            return await self._book_broker_liquidation(sess, s, l, ledger_open=0)
        since = plan.close - WATCH_LEAD
        recent = False
        for f in (fills or {}).values():
            when = str(f.get("filled_at") or "")
            try:
                at = datetime.fromisoformat(when.replace("Z", "+00:00"))
            except ValueError:
                continue
            recent = recent or at >= since
        return recent and await self._book_broker_liquidation(sess, s, l, ledger_open=0)

    async def _classify_hold(self, plan: L.SessionPlan, sess: dict) -> bool:
        """The 16:04 step of a held day (ADR-0022 §2, §3, §10D). True when the day was
        classified (or booked); False sends it to the existing error path (H12)."""
        data = sess["data"]
        want = int(data.get("open_qty") or 0)
        s, l = self._syms(sess)
        ledger = tuple(await self.broker.leg_quantities(s, l))      # a failure: retried
        if want > 0 and hasattr(self.broker, "closed_by_hand"):
            # Before anything is said about expiry: a spread the user closed at Alpaca was not
            # held. Booked or marked there; the stored day is the truth then.
            hand = await self.broker.closed_by_hand(self.key, plan.day, self.clock.now())
            if hand == "wait":
                raise _RetryLater()
            if await self._taken_over(sess):            # also when the five-minute pass was faster
                return True
        account = tuple(await self.broker.account_leg_quantities(s, l))
        if want > 0 and ledger == (want, want) and account == (0, 0):
            await self.clock.sleep(FLAT_CONFIRM_DELAY)      # flat: confirm it twice
            account = tuple(await self.broker.account_leg_quantities(s, l))
        if want > 0 and 0 < max(ledger) and min(ledger) < want and ledger[0] == ledger[1]:
            # The ledger already counts Alpaca's liquidation the watch pass didn't book
            # (the worker was down, or its reads failed): book it now at Alpaca's prices
            # (H3/H4), then classify whatever is left.
            if await self._book_broker_liquidation(sess, s, l, ledger_open=min(ledger)):
                if sess["status"] not in HOLDING:
                    return True
                want = int(data.get("open_qty") or 0)
        elif want > 0 and ledger == (0, 0):
            if await self._book_broker_liquidation(sess, s, l, ledger_open=0):
                return True
            if account == (0, 0):
                # Flat on both sides with no Alpaca liquidation found: closed outside the
                # hold (e.g. the kill switch flattened it before the bell). As the stale
                # path does - never a false "still open after the close".
                await self._mark_flat(sess, "flat at Alpaca at the after-close check "
                                            "(closed outside the hold, e.g. by the kill switch)")
                return True
        price, source = await self._close_price_at(plan)
        if (source != f"the {plan.close - timedelta(minutes=1):%H:%M} close"
                and self.clock.now() < plan.close + timedelta(minutes=4) + BAR_RETRY):
            raise _RetryLater()                 # retry the bar before any fallback
        if source != f"the {plan.close - timedelta(minutes=1):%H:%M} close":
            await self._log(f"QQQ: no {plan.close - timedelta(minutes=1):%H:%M} bar at the "
                            f"after-close check; "
                            f"{'using spot ' + format(price, '.2f') if price is not None else 'no spot either'}",
                            level="warning")
        if want > 0 and ledger == (0, want) and account in ((0, want), (0, 0)):
            return await self._one_leg_left(plan, sess, price, source)        # H5
        if want <= 0 or ledger != (want, want):
            return False
        if account == (0, 0):
            if await self._late_broker_close(plan, sess, s, l):               # H11
                if sess["status"] not in HOLDING:
                    return True
                want = int(data.get("open_qty") or 0)   # partly booked: classify the rest
                if want <= 0:
                    return True
        elif account != (want, want):
            return False                                                      # H12
        kind = self._hold_kind(sess, price)
        figure = await self._book_provisional(sess, kind) if kind != "pin" else None
        nxt = L.next_session_day(plan.day)
        data["held_to_expiry"] = {
            "at": self.clock.now().isoformat(), "kind": kind, "reason": HOLD_REASONS[kind],
            # A pin: the short is assigned - long shares for puts, short for calls.
            "expected_shares": ((100 * want if data["signal"].get("right") == "P" else -100 * want)
                                if kind == "pin" else 0),
            "expected_pnl": figure,                     # = the provisional figure
            "close_price": price, "price_source": source,
            "settles": ("awaiting broker exercise/assignment" if kind != "otm"
                        else "awaiting the broker's expiry booking"),
            "settles_on": nxt.isoformat() if nxt else None}
        reason = HOLD_REASONS["unknown" if price is None else kind]
        from app.strategies.qqq_credit_spread.store import liquidation_note
        reason = liquidation_note(data) + reason          # "Alpaca liquidated 61 of 64 ..."
        data["held_to_expiry"]["reason"] = reason
        sess["status"], sess["reason"] = EXPIRY_PENDING, reason
        await self.store.save(sess)
        px = f"{price:.2f} ({source})" if price is not None else "unknown"
        if kind == "pin":
            from app.strategies.qqq_credit_spread.store import shares_advice
            await self._alert(
                f"QQQ spread {plan.day}: PIN at the close - QQQ {px} vs strikes "
                f"{data['signal']['short_strike']:g}/{data['signal']['long_strike']:g}. "
                f"~{100 * want} shares may be delivered tomorrow. "
                f"{shares_advice(data['held_to_expiry']['expected_shares'])} Shares can reduce buying "
                f"power and block the XSP entry on the same account.", data["held_to_expiry"])
        else:
            what = (f"provisional P&L ${figure:+,.2f}" if figure is not None
                    else "no provisional figure (leg records unreadable)")
            label = "expired worthless" if kind == "otm" else "max loss at expiry"
            await self._alert(f"QQQ spread {plan.day} held to expiry: {label} - QQQ {px}; "
                              f"{what}, booked by the reconciler tomorrow",
                              data["held_to_expiry"], info=True)
        return True

    async def _one_leg_left(self, plan: L.SessionPlan, sess: dict, price: float | None,
                            source: str) -> bool:
        """H5: Alpaca closed the short leg only; the long is left to expire and the
        reconciler books both legs (#56). A normal outcome under hold, not an error -
        unless the long is in the money at the close (exercised into shares: as a pin)."""
        data = sess["data"]
        nxt = L.next_session_day(plan.day)
        shares = self._long_itm(sess, price)
        data["held_to_expiry"] = {
            "at": self.clock.now().isoformat(), "kind": "pin" if shares else "one_leg",
            "reason": HOLD_REASONS["one_leg_itm" if shares else "one_leg"],
            # The long exercised: short shares for puts, long for calls.
            "expected_shares": ((-100 if data["signal"].get("right") == "P" else 100)
                                * int(data.get("open_qty") or 0) if shares else 0),
            "expected_pnl": None, "close_price": price,
            "price_source": source, "settles": "the reconciler books both legs",
            "settles_on": nxt.isoformat() if nxt else None}
        sess["status"], sess["reason"] = EXPIRY_PENDING, data["held_to_expiry"]["reason"]
        await self.store.save(sess)
        px = f"{price:.2f}" if price is not None else "unknown"
        if shares:
            from app.strategies.qqq_credit_spread.store import shares_advice
            await self._alert(
                f"QQQ spread {plan.day}: Alpaca closed the short leg; the LONG is in the "
                f"money at the close (QQQ {px}) and may be exercised into shares tomorrow. "
                f"{shares_advice(data['held_to_expiry']['expected_shares'])} Shares "
                f"can reduce buying power and block the XSP entry.", data["held_to_expiry"])
        else:
            await self._alert(f"QQQ spread {plan.day}: {HOLD_REASONS['one_leg']} (QQQ {px})",
                              data["held_to_expiry"], info=True)
        return True

    async def _shares_held_alert(self, sess: dict) -> None:
        """ADR-0022 §9: QQQ shares delivered by an earlier pin day still open at today's
        signal - one alert a day naming the lot (persisted), then enter as usual. A read
        failure never blocks the entry."""
        data = sess["data"]
        if data.get("shares_alerted"):
            return
        try:
            lots = await self.store.shares_open_sessions(self.key)
        except Exception:  # noqa: BLE001
            logger.exception("QQQ shares_open read failed at the signal")
            return
        held = [(int(((x["data"].get("expiry") or {}).get("shares")) or 0), x["session_date"])
                for x in lots]
        held = [(n, d) for n, d in held if n]
        if not held:
            return
        data["shares_alerted"] = True
        await self.store.save(sess)
        what = ", ".join(f"{n:+d} from {d}" for n, d in held)
        await self._alert(f"QQQ entry today while delivered QQQ shares are still open ({what}): "
                          f"entering as usual - the shares need booking/closing by hand and "
                          f"can reduce buying power.")

    async def _book_provisional(self, sess: dict, kind: str = "itm") -> float | None:
        """Book the held spread's max loss as the day's provisional realized P&L: what
        was already booked (partial closes) plus what the reconciler will book for the
        open legs if they are exercised/assigned as expected (store.provisional_max_loss,
        recomputed from the leg records now, not the 15:55 estimate). ``base`` keeps the
        pre-provisional figure so the reconciler adds the actual outcome to it, never to
        the provisional one. None (and nothing booked) when the legs can't be read."""
        data = sess["data"]
        width = abs(data["signal"]["long_strike"] - data["signal"]["short_strike"])
        try:
            held_pnl = (await self.store.provisional_max_loss(
                data.get("trade_ids"), data.get("leg_quantity"), width,
                self.p.fees_per_contract) if kind == "itm" else
                await self.store.provisional_expiry(
                    data.get("trade_ids"), data.get("leg_quantity"), width,
                    self.p.fees_per_contract, kind))
        except Exception:  # noqa: BLE001 - the status change must not depend on it
            logger.exception("QQQ provisional max loss could not be computed")
            held_pnl = None
        if held_pnl is None:
            await self._log("QQQ spread held to expiry: no provisional P&L booked (leg "
                            "records unreadable); the expiry reconciler books the day",
                            level="warning")
            return None
        base = sess.get("realized_pnl")
        total = round((base or 0.0) + held_pnl, 2)
        data["provisional_pnl"] = {"pnl": total, "base": base, "status": "provisional",
                                   "reason": (self.store.PROVISIONAL_REASON if kind == "itm"
                                              else self.store.PROVISIONAL_REASONS[kind]),
                                   "at": self.clock.now().isoformat()}
        sess["realized_pnl"] = total
        return total

    async def _resolve_stale(self, old: dict) -> None:
        """An earlier day still marked holding. The copy from ``unresolved_before`` may
        be stale by the time it's saved (the expiry reconciler writes the same row, e.g.
        ``data["expiry_alerts"]``), so the broker is read FIRST and the row re-read
        just before any change; a row expiry already resolved is left alone."""
        has_signal = bool(old["data"].get("signal"))
        sq = lq = 0
        if has_signal:
            s, l = self._syms(old)
            sq, lq = await self.broker.leg_quantities(s, l)
        fresh = await self.store.get_session(self.key, old["session_date"])
        if fresh is None or fresh["status"] not in HOLDING:
            return                               # resolved elsewhere meanwhile
        old = fresh                              # never save the stale copy
        if not has_signal:
            old["status"], old["reason"] = "failed", "interrupted before any order"
            await self.store.save(old)
            return
        if old["status"] == "entering":
            # R12: an entry left unsettled on an earlier day goes through R9b (look up
            # its unsettled orders and the fills), never a quiet "closed". What it holds is
            # recorded first: the expiry booking below needs the leg records.
            await self._entering_after_close(old, stale=True)
            if old["status"] not in HOLDING:
                return
        if old["data"].get("close_unsettled"):
            # U = unsettled + close_unsettled (ARCHITECT): a close of this day may have
            # filled - book it at its own fill before the ledger is read as "flat"; one
            # still unknown is retried on the next stale pass, never marked flat.
            state, _ = await self._resolve_close_unsettled(old)
            if state == "done" or old["status"] not in HOLDING:
                return
            if state == "unknown":
                await self._log(f"QQQ spread {old['session_date']}: a close order's state is "
                                f"still unknown on a later start; retrying", level="warning")
                return
        if hasattr(self.broker, "closed_by_hand"):      # closed at Alpaca while the app was off
            hand = await self.broker.closed_by_hand(self.key, old["session_date"], self.clock.now())
            if hand == "wait" or await self._taken_over(old):
                return
        if sq == 0 and lq == 0:
            if await self._book_broker_liquidation(old, s, l):
                return
            await self._mark_flat(old, "flat at Alpaca on a later start")
            return
        old["status"], old["reason"] = "error", f"legs still held after expiry day " \
                                                f"(short {sq}, long {lq})"
        await self.store.save(old)
        await self._alert(f"QQQ spread from {old['session_date']} still shows legs at "
                          f"Alpaca after its expiry day - check the account")


def _acct() -> str:
    """"Alpaca paper" (unchanged) or "Alpaca LIVE", for messages."""
    from app.broker.account_mode import account_label
    return account_label()
