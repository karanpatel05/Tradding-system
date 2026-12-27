"""0DTE iron fly runner: one session per trading day.

    09:45 ET  guards -> size -> persist "entering" -> 4-leg combo (or wings-first leg-in)
    intraday  per-short-leg 1.5x stop on the buy-to-close price, legs independent,
              wings never stopped, no profit target, no adjustment
    close     XSP (cash-settled) settles surviving legs at intrinsic against the
              index's 4:00 pm settlement value. (The physically settled SPY fly and
              its broker-expiry path were removed under ADR-0013.)

State lives in the ``xsp_fly_sessions`` row (one per day, unique) and in one
TradeRecord per filled leg, saved after every change, so a restart never re-enters a
day and resumes open legs with their stop levels. Clock, feed and executor are
injected, so the whole day runs in tests on simulated time.
"""
from __future__ import annotations

import asyncio
import re
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.strategies.iron_fly import calendar as cal
from app.strategies.iron_fly import logic as L
from app.strategies.iron_fly import store
from app.strategies.iron_fly.params import IronFlyParams

logger = logging.getLogger("trading.iron_fly")
CALENDAR_DOWN = "trading calendar unavailable"      # trading_calendar.skip_reason's prefix
PAUSED_IN_WAIT = "paused during the calendar wait"
_SETTLE_PX = re.compile(r"XSP_px=([0-9]+(?:\.[0-9]+)?)")
ET = ZoneInfo("America/New_York")

OPEN_STATES = ("open", "stopping")
TERMINAL_LEG = ("stopped", "settled", "closed", "abandoned")


class RealClock:
    def now(self) -> datetime:
        return datetime.now(ET)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


FUND_UNAVAILABLE = "fund snapshot unavailable: Alpaca equity not readable"


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class IronFlyRunner:
    def __init__(self, key: str, params: IronFlyParams, feed, executor, clock, *,
                 equity_fn, alert_fn=None, entries_paused_fn=None, fund_fn=None) -> None:
        self.key = key
        self.p = params
        if errors := params.validate():
            raise ValueError("; ".join(errors))
        if key == "xsp_iron_fly" and key != f"{params.ticker.lower()}_iron_fly":
            raise ValueError("iron fly strategy key must match the configured underlying")
        self.feed = feed
        self.ex = executor
        self.clock = clock
        self.equity_fn = equity_fn          # starting equity + realized P&L
        self.entries_paused_fn = entries_paused_fn
        # Daily fund snapshot sizing (date -> FundSizing | None). None keeps equity_fn sizing.
        self.fund_fn = fund_fn
        self.alert_fn = alert_fn
        self._alert_prefix = f"{params.ticker.lower()}_fly"
        self._contracts: dict[date, list] = {}
        self._trueup_fail_alerted: date | None = None   # one alert per day on a failed read
        self._stream_woke: dict = {}   # (day, role) -> (stop order id, what woke it) last used
        # (session_date, role) -> clock time a short leg was first seen past its stop on
        # a usable quote; the stop fires only if it is still past on a check >= the
        # confirm window later (a one-tick stub/spike never fires).
        self._stop_seen: dict[tuple, datetime] = {}
        # Held-stop alert (alerting only): (session_date, role) -> when the guard started
        # holding that short's stop back; and which episodes already alerted.
        self._held_since: dict[tuple, datetime] = {}
        # option symbol -> (receive time of its newest quote, underlying price when first seen):
        # how far the index has moved since a (possibly quiet) leg last quoted.
        self._spot_at_quote: dict[str, tuple] = {}
        self._close_lookup_failing: set[date] = set()   # days whose lookup is failing
        self._skip_alerted: set[date] = set()           # fail-closed skips already raised
        # day -> (first, last) time the calendar was seen down. On the runner, so an error
        # mid-wait and run_forever's retry don't restart the clock.
        self._calendar_down: dict[date, tuple[datetime, datetime]] = {}
        self._held_alerted: set[tuple] = set()
        self._reject_alerted: set = set()
        self._bs_polled: dict = {}        # (date, role) -> last broker-stop read
        self._backstop_since: dict = {}   # (date, role) -> app stop condition first seen
        self._stop_close_orders: dict = {}  # (date, role) -> resting mid stop close
        self._stop_close_rejects: dict = {}  # (date, role) -> (rejects, next try at)
        self._last_miss = ""          # why the latest entry order did not fill

    # ------------------------------------------------------------------ utilities
    async def _log(self, msg: str, category: str = "decision", level: str = "info",
                   data: dict | None = None) -> None:
        getattr(logger, "warning" if level == "warning" else
                "error" if level == "error" else "info")("[%s] %s", self.key, msg)
        from app.services.journal import log_event
        await log_event(msg, category=category, level=level, strategy_key=self.key,
                        symbol=self.p.ticker, data=data)

    async def _alert(self, kind: str, msg: str, data: dict | None = None) -> None:
        if self.alert_fn is not None:
            try:
                await self.alert_fn(kind, msg, data)
            except Exception:  # noqa: BLE001
                logger.exception("alert failed")

    async def _skip_notice(self, d: date, reason: str, *, at_entry: bool = False) -> None:
        """A day the calendar says not to trade. A weekend or exchange holiday is quiet.
        A fail-closed skip (no calendar build, or a day past its horizon) could be a
        real trading day lost, so under the never-skip rule (user 2026-12-24) it is
        logged and alerted, once per day; so is an Alpaca "closed" (calendar_check
        alerts the mismatch too)."""
        if reason in ("weekend", "exchange holiday") or d in self._skip_alerted:
            return
        self._skip_alerted.add(d)
        msg = f"{d}: {self.p.ticker} fly skipped{' at entry' if at_entry else ''}, {reason}"
        await self._log(msg, level="error" if "fail closed" in reason else "warning")
        await self._alert(f"{self._alert_prefix}_day_skipped", msg)

    def _calendar_day(self, d: date) -> tuple[str | None, datetime | None]:
        """(why the day doesn't trade or None, its close). A lookup that raises reads as
        CALENDAR_DOWN, so it is waited out and reported like a calendar never built."""
        try:
            return cal.skip_reason(d), cal.close_time(d)
        except Exception as exc:  # noqa: BLE001 - a calendar fault must not lose the day
            return f"{CALENDAR_DOWN} (lookup failed: {exc!r}; fail closed)", None

    def _saw_calendar_down(self, d: date) -> None:
        now = self.clock.now()
        self._calendar_down[d] = (self._calendar_down.get(d, (now, now))[0], now)

    def _held_by_calendar(self, d: date, grace_end: datetime) -> bool:
        """The calendar, not a late start, is why the entry is late: it was down when the
        day's signal could still be met, and still down within the last grace window. A
        blip at 08:00, or the process asleep during the wait, then waking at 13:30, is a
        late start ("missed"), never a 13:30 entry (CODE REVIEWER #241)."""
        if d not in self._calendar_down:
            return False
        first, last = self._calendar_down[d]
        return (first <= grace_end and self.clock.now() - last
                <= timedelta(seconds=self.p.entry_grace_seconds))

    async def _await_calendar(self, d: date, reason: str, held: dict | None,
                              manage_only: bool) -> tuple[str | None, datetime | None]:
        """No calendar build has succeeded yet, or the lookup fails. trading_calendar
        retries a build (30 s to 5 min apart), so re-check until the regular-day entry
        cutoff rather than lose the day (user 2026-12-24: trade every trading day).
        Returns _calendar_day's answer once there is one (reason None: it trades), or as
        the reason PAUSED_IN_WAIT if entries were paused, or the last failure at the
        cutoff. A real half day's earlier cutoff is applied by the caller, once the
        calendar can name it. ``held``: a "waiting" row from before a restart."""
        cutoff = datetime.combine(d, self.p.entry_fill_cutoff, tzinfo=ET)
        self._saw_calendar_down(d)
        if self.clock.now() < cutoff:
            await self._log(f"{d}: {reason}; re-checking until the {cutoff:%H:%M} ET entry "
                            "cutoff", level="warning")
        while True:
            if manage_only or await self._entries_paused():
                if held is None:
                    return PAUSED_IN_WAIT, None
                held.update(status="skipped", closed_time=self.clock.now(),
                            reason="strategy paused during the entry wait (no order was sent)")
                await store.save(held)
                return PAUSED_IN_WAIT, None
            if self.clock.now() >= cutoff:
                why = f"{reason}, still down at the {cutoff:%H:%M} ET entry cutoff"
                if held is not None:
                    held.update(status="skipped", reason=why, closed_time=self.clock.now())
                    await store.save(held)
                return why, None
            await self.clock.sleep(5.0)
            latest, close = self._calendar_day(d)
            if not (latest or "").startswith(CALENDAR_DOWN):
                await self._log(f"{d}: trading calendar available again "
                                f"({latest or 'a trading day'})", level="warning")
                return latest, close
            self._saw_calendar_down(d)
            reason = latest

    async def _sleep_until(self, dt: datetime) -> None:
        while (rem := (dt - self.clock.now()).total_seconds()) > 0:
            await self.clock.sleep(min(rem, 300.0))

    async def _entries_paused(self) -> bool:
        return self.entries_paused_fn is not None and await self.entries_paused_fn()

    def _legs_open(self, s: dict) -> list[dict]:
        return [l for l in s["legs"] if l.get("status") in OPEN_STATES
                and int(l.get("qty") or 0) > int(l.get("exit_qty") or 0)]

    def _record_fill(self, s: dict, leg: dict, side: str, qty: int, price: float,
                     mid: float | None, kind: str, fee: bool = True,
                     order_id: str = "") -> None:
        slip = None
        if mid is not None:
            slip = round((price - mid) if side == "BUY" else (mid - price), 4)
        s["fills"].append({"ts": _iso(self.clock.now()), "role": leg["role"],
                           "symbol": leg["symbol"], "side": side, "qty": qty,
                           "price": price, "mid": mid, "slippage_vs_mid": slip,
                           "kind": kind, "fee": self.p.fees_per_contract * qty if fee else 0.0,
                           "order_id": order_id or None})
        if fee:
            s["fees"] = round(float(s.get("fees") or 0) + self.p.fees_per_contract * qty, 4)

    def _add_exit(self, leg: dict, qty: int, price: float, by_order: bool) -> None:
        prev_q = int(leg.get("exit_qty") or 0)
        prev_px = float(leg.get("exit_price") or 0.0)
        leg["exit_qty"] = prev_q + qty
        leg["exit_price"] = (prev_px * prev_q + price * qty) / leg["exit_qty"]
        if by_order:
            leg["order_exit_qty"] = int(leg.get("order_exit_qty") or 0) + qty

    # Fills that aren't the leg's own entry or closing orders: an unwind of excess
    # contracts (its fees stay in the session's other fees) and the fee-free settlement
    # and abandon bookings.
    _NOT_LEG_CLOSE = ("entry", "unwind", "settle", "abandon")

    def _leg_fees(self, s: dict, leg: dict) -> float:
        """The leg's fees from the fills actually booked, not recomputed at today's rate,
        so the legs (TradeRecords, journal) and the session agree even when
        fees_per_contract changed mid-session (2026-12-09: $1.00 entry, $0.61 after the
        restart). Entry: that role's entry-fill fees per contract x the leg's quantity
        (contracts later unwound as excess keep their fees in the session's other
        fees). Exit: the fees of that role's closing fills (stops, closes, flattens)."""
        role, qty = leg["role"], int(leg["qty"])
        fills = [f for f in s.get("fills") or [] if f.get("role") == role]
        entry = [f for f in fills if f.get("kind") == "entry"]
        entry_qty = sum(int(f.get("qty") or 0) for f in entry)
        if entry_qty:
            entry_fees = sum(float(f.get("fee") or 0) for f in entry) / entry_qty * qty
        else:                                     # no entry fills recorded (legacy rows)
            entry_fees = self.p.fees_per_contract * qty
        exit_fees = sum(float(f.get("fee") or 0) for f in fills
                        if f.get("kind") not in self._NOT_LEG_CLOSE)
        return entry_fees + exit_fees

    async def _finish_leg(self, s: dict, leg: dict, status: str, reason: str) -> None:
        now = self.clock.now()
        qty = int(leg["qty"])
        gross = L.leg_gross_pnl(leg["action"], leg["entry_price"], leg["exit_price"], qty,
                                self.p.multiplier)
        fees = self._leg_fees(s, leg)
        leg.update(status=status, exit_reason=reason, exit_time=_iso(now),
                   fees=round(fees, 4), pnl=round(gross - fees, 2))
        await store.close_leg_trade(leg.get("trade_id"), leg["exit_price"], leg["pnl"], now,
                                    session=s)

    # ------------------------------------------------------------------ main loop
    async def run_forever(self, *, manage_only: bool = False) -> None:
        errs = self.p.validate()
        if errs:
            await self._log(f"invalid parameters, not running: {errs}", level="error")
            return
        await self._log(f"{self.p.ticker} iron fly worker started (mode={self.p.mode}, executor="
                        f"{self.ex.name}; real {_acct_label()} orders and fills)",
                        category="action", data={"params": _params_dict(self.p)})
        try:
            while True:
                d = self.clock.now().date()
                try:
                    await self.recover_stale(d)
                    await self.run_session(d, manage_only=manage_only)
                    if manage_only or await self._entries_paused():
                        manage_only = True
                        if not await store.has_unfinished(self.key):
                            return
                        await self.clock.sleep(300)
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep the worker alive
                    logger.exception("%s fly session error", self.p.ticker)
                    await self._log(f"session error: {exc!r}", level="error")
                    await self._alert(f"{self._alert_prefix}_error", f"{self.p.ticker} fly session error: {exc!r}")
                    await self.clock.sleep(30.0)
                    continue
                await self._sleep_until(datetime.combine(d + timedelta(days=1), time(8, 0),
                                                         tzinfo=ET))
        except asyncio.CancelledError:
            try:
                n = await asyncio.wait_for(self.ex.cancel_all(), 10.0)
            except BaseException:  # noqa: BLE001
                n = "unknown"
            await self._log(f"worker stopped; working orders cancelled ({n}). Open legs "
                            "stay recorded and resume on the next start.",
                            category="action")
            raise

    async def run_session(self, d: date, *, manage_only: bool = False) -> dict | None:
        reason, close_dt = self._calendar_day(d)
        if reason and "fail closed" in reason:
            held = await store.get_session(self.key, d)
            if held is not None and held["status"] != "waiting":
                # A restart with the calendar down. The day already traded or ended, so it
                # isn't lost; a held fly is managed off its stored close. "Fail closed"
                # stops new entries, never the exits.
                if held["status"] in ("entering", "open"):
                    await self._log(f"{d}: {reason}; managing the open session off its "
                                    "stored close", level="warning")
                reason = None
            elif reason.startswith(CALENDAR_DOWN):
                if d.weekday() >= 5:
                    return None                  # a weekend, calendar or not
                if held is None and (manage_only or await self._entries_paused()):
                    return None                  # no entry to wait for
                reason, close_dt = await self._await_calendar(d, reason, held, manage_only)
                if reason == PAUSED_IN_WAIT:
                    return None
        if reason:
            await self._skip_notice(d, reason)
            return None
        s = await store.get_session(self.key, d)
        if s is not None and s["status"] == "waiting":
            # A 09:45 wait that began in time (user 2026-12-15, like QQQ's
            # data.entry_waiting): a restart resumes it off live data instead of finishing
            # the day as a late start. Nothing was sent while waiting.
            if manage_only or await self._entries_paused():
                s.update(status="skipped", reason="strategy paused during the entry wait "
                         "(no order was sent)", closed_time=self.clock.now())
                await store.save(s)
                return s
            w = (s.get("reconciliation") or {}).get("entry_waiting") or {}
            await self._log(f"{d}: restart: resuming the entry wait that began at "
                            f"{w.get('since')} ({w.get('kind')}: {w.get('why')})",
                            level="warning", category="action")
            s = await self._enter(d, close_dt, waiting=s)
        elif s is not None:
            s = await self._recover_today(s)
        else:
            if manage_only or await self._entries_paused():
                return None
            now = self.clock.now()
            entry_dt = datetime.combine(d, self.p.entry_time, tzinfo=ET)
            grace_end = entry_dt + timedelta(seconds=self.p.entry_grace_seconds)
            if now >= close_dt and d not in self._calendar_down:
                return None
            if now < entry_dt:
                prime_at = entry_dt - timedelta(seconds=self.p.prime_seconds_before)
                if self.p.prime_seconds_before:
                    if now < prime_at:
                        await self._sleep_until(prime_at)
                    if not await self._entries_paused():
                        await self._prime(d, entry_dt)
                await self._sleep_until(entry_dt)
                if await self._entries_paused():
                    return None
            reason, latest = self._calendar_day(d)
            if (reason or "").startswith(CALENDAR_DOWN):   # the lookup broke since 08:00
                reason, latest = await self._await_calendar(d, reason, None, manage_only)
                if reason == PAUSED_IN_WAIT:
                    return None
            if reason:                  # e.g. the morning check said closed after 08:00
                await self._skip_notice(d, reason, at_entry=True)
                return None
            close_dt = latest or close_dt                  # a close lowered since 08:00
            now = self.clock.now()
            # In time for the signal but held up by the calendar: like a data wait, the
            # entry may still go until the cutoff. A late start stays "missed".
            late_ok = self._held_by_calendar(d, grace_end)
            if late_ok and now >= (cutoff := self._cutoff_for(d, close_dt)):
                why = (f"the trading calendar was unavailable until {now:%H:%M} ET, past the "
                       f"{cutoff:%H:%M} ET entry cutoff (no order sent)")
                s = await store.create_session(self.key, d, status="skipped", reason=why,
                                               mode=self.p.mode, ticker=self.p.ticker,
                                               closed_time=now)
                await self._skip_notice(d, why)
                return s
            if now > grace_end and not late_ok:
                s = await store.create_session(
                    self.key, d, status="missed", mode=self.p.mode, ticker=self.p.ticker,
                    reason=f"worker started at {now:%H:%M:%S} ET, after the "
                           f"{self.p.entry_time:%H:%M} entry window")
                if s is not None:
                    await self._log(f"{d}: entry missed ({s['reason']})")
                return s
            s = await self._enter(d, close_dt, late=late_ok and now > grace_end)
        if s is None or s["status"] != "open":
            return s
        await self._manage(s)
        return s

    # ------------------------------------------------------------------ recovery
    async def _unbooked_fills(self, s: dict) -> list[str]:
        """The app-tagged Alpaca orders with fills on this session's legs whose order id
        the session never booked, as "SYMBOL side qty (order ID)". Best effort: a read
        error, or a fill that is a leg of a multi-leg order, isn't listed (the caller
        falls back to the symbol and quantity)."""
        from app.strategies.iron_fly.alpaca_executor import filled_qty, occ as occ_of
        if not hasattr(self.ex, "orders_on"):
            return []
        booked = {str(f.get("order_id")) for f in s.get("fills") or [] if f.get("order_id")}
        booked |= {str((l.get("broker_stop") or {}).get("order_id"))
                   for l in s.get("legs") or [] if (l.get("broker_stop") or {}).get("order_id")}
        out = []
        for leg in s.get("legs") or []:
            try:
                rows = await self.ex.orders_on(leg, open_only=False)
            except Exception:  # noqa: BLE001 - naming is best effort
                continue
            for o in rows:
                if filled_qty(o) > 0 and str(o.get("id")) not in booked:
                    out.append(_unbooked_note(o, occ_of(leg)))
        return out

    def _expected_broker(self, s: dict) -> dict[str, int]:
        return store.expected_broker(s)

    async def _broker_check_on_restart(self, s: dict) -> bool:
        """Real-order executors only: cancel anything a crash left working on today's
        symbols, then require Alpaca's app-owned fills to match the session's. A
        mismatch (e.g. a fill that landed after the crash) halts this strategy. True = ok."""
        if not hasattr(self.ex, "check_positions") or s.get("mode") != "alpaca_paper":
            return True
        for leg in s.get("legs") or []:
            # An unknown stop placement before the crash: if Alpaca has it, adopt it now
            # so it is kept (and read back below) instead of swept.
            bs = leg.get("broker_stop") or {}
            if bs.get("status") == "unresolved" and bs.get("ref") and hasattr(self.ex, "find_order"):
                kind, o = await self.ex.find_order(bs["ref"])
                if kind == "found" and o and o.get("id"):
                    bs["status"], bs["order_id"] = "working", str(o["id"])
                    bs.update(recorded=0, notional=0.0, adopted=_iso(self.clock.now()))
                    await store.save(s)
                    await self._log(f"restart: broker stop for {leg['role']} found by its "
                                    f"client id (ref {bs['ref']}): adopted order {o['id']}")
        keep = {l["broker_stop"]["order_id"] for l in s.get("legs") or []
                if self._broker_stop_working(l)}
        n, problem = await self.ex.cancel_working_for(s.get("legs") or [], keep=keep)
        if problem:
            await self._fatal(s, f"restart: {problem}")
            return False
        if n:
            await self._log(f"restart: cancelled {n} working Alpaca order(s) on today's legs",
                            level="warning")
        for leg in s.get("legs") or []:
            if self._broker_stop_working(leg):
                if await self._sync_broker_stop(s, leg) == "unreadable":
                    await self._fatal(s, f"restart: broker stop {leg['broker_stop']['order_id']} "
                                         f"for {leg['role']} unreadable", leg=leg)
                    return False
                if s["status"] == "error":
                    return False
        issues = await self.ex.check_positions(self._expected_broker(s))
        if issues:
            await self._fatal(s, "restart: Alpaca positions differ from the session: "
                                 + "; ".join(issues))
            return False
        return True

    async def _recover_today(self, s: dict) -> dict:
        if s["status"] in ("entering", "open") and (s.get("mode") or "sim") != self.p.mode:
            # Never manage a fly with a different executor than the one that opened it
            # (a sim fly must not send closes to Alpaca, an Alpaca fly must not be
            # "closed" by simulated fills). Leave it for a human; nothing is changed.
            msg = (f"{s['session_date']}: open session was opened in mode "
                   f"{s.get('mode') or 'sim'} but the strategy now runs in {self.p.mode}; "
                   "not managing it. Switch the mode back or close it by hand.")
            await self._log(msg, level="error")
            await self._alert(f"{self._alert_prefix}_mode_mismatch", msg)
            return {**s, "status": "mode_mismatch"}
        if s["status"] == "entering":
            if not await self._broker_check_on_restart(s):
                return s
            return await self._resume_entry(s)
        if s["status"] != "open":
            return s
        await self._detect_killed(s)
        if s["status"] == "open" and not await self._broker_check_on_restart(s):
            return s
        if s["status"] == "open":
            await self._log(f"{s['session_date']}: resuming open fly x{s['contracts']} "
                            f"(stops {[(l['role'], l.get('stop_level')) for l in s['legs'] if l['action'] == 'SELL']})",
                            category="action")
            # An open short with no broker stop on record (opened while broker stops were
            # off, or a crash before the stop was saved: the restart check above has
            # already cancelled any unrecorded order on its symbol) gets one now. Legs
            # whose stop is working, paused, rejected or ended keep their state.
            close = self._session_close(s)       # earlier of stored and shared (ADR-0027)
            if close and self.clock.now() < close and self.p.broker_stops:
                await self._place_broker_stops(s)
                # The restart check swept the day's symbols (nothing unrecorded rests on
                # them); an unresolved stop whose ref is confirmed absent is placed again.
                for leg in self._legs_open(s):
                    if s["status"] != "open":
                        break
                    if leg["action"] == "SELL" and leg["status"] == "open" and \
                            (leg.get("broker_stop") or {}).get("status") == "unresolved":
                        await self._resolve_broker_stop(s, leg, restart=True)
        return s

    async def _detect_killed(self, s: dict) -> None:
        """Legs whose TradeRecord was closed outside the runner (the kill switch's
        close_open_trades) are done for the day, exit price unknown."""
        ids = [l["trade_id"] for l in s["legs"] if l.get("trade_id")]
        states = await store.trade_states(ids)
        hit = [l for l in self._legs_open(s)
               if states.get(l.get("trade_id"), {}).get("status") == "closed"]
        if not hit:
            return
        for l in hit:
            l.update(status="abandoned", exit_reason="kill_switch",
                     exit_time=_iso(self.clock.now()))
        if not self._legs_open(s):
            s["status"] = "killed"
            s["reason"] = "legs closed by the kill switch; exit prices unknown"
            s["closed_time"] = self.clock.now()
        await store.save(s)
        await self._log(f"{s['session_date']}: {len(hit)} leg(s) closed by the kill switch; "
                        "not managed further today", level="warning")

    async def _resume_entry(self, s: dict) -> dict:
        """A restart found the day mid-entry. Every fill was saved as it happened (and the
        restart check has already confirmed Alpaca agrees), so filled legs are positions. Before the
        close: unwind whatever does not pair up (excess body first) and manage the
        matched fly. At or after the close: open the filled legs as they are and hand them
        to broker-confirmed expiry reconciliation. Never re-enters."""
        d = s["session_date"]
        legs = s.get("legs") or []
        if not any(int(l.get("qty") or 0) for l in legs):
            s.update(status="failed", closed_time=self.clock.now(),
                     reason="interrupted during entry before any fill (any working order was "
                            "cancelled on restart); not re-entering today")
            await store.save(s)
            await self._log(f"{d}: {s['reason']}", level="warning")
            return s
        close = self._session_close(s)           # earlier of stored and shared (ADR-0027)
        if close and self.clock.now() < close:
            f = min(int(l.get("qty") or 0) for l in legs)
            excess = [l for l in legs if int(l.get("qty") or 0) > f]
            if excess:
                await self._await_quotes(excess)
            for role in L.SHORT_ROLES + L.LONG_ROLES:
                leg = self._leg(s, role)
                await self._unwind(s, leg, int(leg.get("qty") or 0) - f)
            if s["status"] == "error":      # an unwind failed
                return s
            if f == 0:
                s.update(status="failed", contracts=0, closed_time=self.clock.now(),
                         realized_pnl=round(float(s["extra_pnl"]) - float(s["fees"]), 2),
                         reason="interrupted during entry; unmatched fills unwound, no fly "
                                "opened; not re-entering today")
                await store.save(s)
                await self._log(f"{d}: {s['reason']}", level="warning")
                return s
        await self._activate(s)
        await self._log(
            f"{d}: resumed an interrupted entry: opened "
            f"{[(l['role'], l['qty']) for l in legs if int(l.get('qty') or 0)]}"
            + ("" if self.clock.now() < close else "; the legs go to cash settlement"),
            level="warning", category="action")
        return s

    async def _await_quotes(self, legs: list[dict], timeout: float = 120.0) -> None:
        """After a restart nothing is subscribed yet and the quote cache is empty:
        subscribe the legs and give the feed time to deliver fresh quotes before any
        close order is sized off them."""
        await self.feed.subscribe([l["symbol"] for l in legs])
        deadline = self.clock.now() + timedelta(seconds=timeout)
        while self.clock.now() < deadline:
            now = self.clock.now()
            qs = [self.feed.quote(l["symbol"]) for l in legs]
            if self.feed.data_ready() and all(
                    q is not None and (age := q.age(now)) is not None
                    and 0 <= age <= self.p.feed_stale_alert_seconds for q in qs):
                return
            await self.clock.sleep(1.0)
        await self._log("quotes for the legs to unwind did not arrive within "
                        f"{timeout:.0f}s; unwinding anyway", level="warning")

    async def recover_stale(self, today: date) -> None:
        for s in await store.unfinished_before(self.key, today):
            await self._recover_stale_cash(s)
        await self._true_up_settlements(today)

    # ------------------------------------------------------------ settlement true-up
    def _settlement_pending(self, s: dict, today: date) -> bool:
        """A settled Alpaca-paper day before today whose cash settlement is still the
        app's provisional booking. Days settled before the true-up existed count from
        settlement_trueup_since (unset: only days marked provisional)."""
        if s.get("status") != "settled" or s.get("mode") != "alpaca_paper":
            return False
        if s["session_date"] >= today:
            return False
        st = (s.get("reconciliation") or {}).get("settlement")
        if st is not None:
            return st.get("status") == "provisional"
        since = self.p.settlement_trueup_since
        return since is not None and s["session_date"] >= since and any(
            f.get("kind") == "settle" for f in s.get("fills") or [])

    async def _true_up_settlements(self, today: date) -> None:
        since = self.p.settlement_trueup_since
        start = min(since, today - timedelta(days=30)) if since else today - timedelta(days=30)
        for s in await store.settled_since(self.key, start):
            if not self._settlement_pending(s, today):
                continue
            try:
                await self._true_up_settlement(s, today)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - retried on the next pass
                logger.warning("%s settlement true-up failed for %s", self.p.ticker,
                               s.get("session_date"), exc_info=True)
                if self._trueup_fail_alerted != today:
                    self._trueup_fail_alerted = today
                    await self._alert(f"{self._alert_prefix}_settlement",
                                      f"{self.p.ticker} fly: settlement true-up for "
                                      f"{s.get('session_date')} failed ({exc!r}); retried "
                                      "on the next pass")

    async def _true_up_settlement(self, s: dict, today: date | None = None) -> None:
        """User decision 2026-12-18: an XSP day booked at the app's 16:01 index read is
        trued up to Alpaca's official cash settlement once it posts (next morning).

        Evidence must be complete and consistent, else nothing is booked:
        - every OPCSH names the same value (``XSP_px=…`` in its description);
        - every settled leg has its own row: a leg in the money at that value needs
          OPCSH cash (summed per leg, signed: + received for a long, - paid for a short)
          equal to intrinsic x qty x multiplier; a leg out of the money needs OPEXP and
          no cash;
        - with no OPCSH at all, every leg needs OPEXP (then nothing settled in the
          money: if the app booked one in the money that is a "mismatch").
        Missing rows -> stays provisional (retried; alerted once if still missing after
        two days); contradictory rows -> "ambiguous"; both alerted once and left for a
        human. Otherwise every settled leg is re-booked at intrinsic vs Alpaca's value
        (leg exit and P&L, settle fill, closed TradeRecord, session settlement price and
        realized P&L), audited in reconciliation.settlement. Read-only at the broker."""
        from app.broker import activities
        from app.broker.alpaca_client import occ_unpadded
        from app.strategies.iron_fly.alpaca_executor import occ as occ_of
        d = s["session_date"]
        rec = dict(s.get("reconciliation") or {})
        st = dict(rec.get("settlement") or {"app_px": s.get("settlement_price"),
                                            "status": "provisional"})
        app_px = float(st.get("app_px") if st.get("app_px") is not None
                       else s["settlement_price"])
        settle = [f for f in s.get("fills") or [] if f.get("kind") == "settle"]
        legs = {l["role"]: l for l in s["legs"]}
        by_role = {}
        for f in settle:
            by_role.setdefault(f["role"], []).append(f)
        syms = {occ_unpadded(occ_of(legs[r])): r for r in by_role}
        # The activities' date is the trade date; Alpaca's date query is off by a day,
        # so read a window and keep each row on its own date.
        rows = await activities.account_activities(
            ("OPCSH", "OPEXP", "OPEXC", "OPASN"), after=d - timedelta(days=1),
            until=d + timedelta(days=4))
        mine = {}
        for r in rows:
            sym = occ_unpadded(r.get("symbol") or "")
            if str(r.get("date") or "") == d.isoformat() and sym in syms:
                mine.setdefault(syms[sym], []).append(r)
        pxs: set[float] = set()
        for role, rs in mine.items():
            for r in rs:
                if r.get("activity_type") != "OPCSH":
                    continue
                m = _SETTLE_PX.search(str(r.get("description") or ""))
                if not m:
                    return await self._settlement_note(s, rec, st, "ambiguous",
                                                       f"OPCSH {r.get('id')} has no XSP_px")
                pxs.add(round(float(m.group(1)), 4))
        if len(pxs) > 1:
            return await self._settlement_note(s, rec, st, "ambiguous",
                                               f"OPCSH values disagree: {sorted(pxs)}")
        bpx = next(iter(pxs)) if pxs else None
        for role, fs in by_role.items():
            leg, rs = legs[role], mine.get(role, [])
            cash = [r for r in rs if r.get("activity_type") == "OPCSH"]
            expired = any(r.get("activity_type") == "OPEXP" for r in rs)
            q = sum(int(f["qty"]) for f in fs)
            if bpx is None:
                if not expired:
                    return await self._settlement_wait(s, rec, st, today, f"{role} not posted")
                continue
            iv = L.intrinsic(leg["right"], leg["strike"], bpx)
            if iv > 0:
                if not cash:
                    if expired:
                        return await self._settlement_note(
                            s, rec, st, "ambiguous",
                            f"{role} expired at Alpaca but is in the money at {bpx:g}")
                    return await self._settlement_wait(s, rec, st, today,
                                                       f"{role} cash not posted")
                sign = 1 if leg["action"] == "BUY" else -1
                want = round(sign * iv * q * self.p.multiplier, 2)
                got = round(sum(float(r.get("net_amount") or 0) for r in cash), 2)
                if abs(got - want) > 0.005:
                    return await self._settlement_note(
                        s, rec, st, "ambiguous",
                        f"{role} cash {got:+.2f} != {want:+.2f} (intrinsic at {bpx:g})")
            else:
                if cash:
                    return await self._settlement_note(
                        s, rec, st, "ambiguous",
                        f"{role} has OPCSH cash but is out of the money at {bpx:g}")
                if not expired:
                    return await self._settlement_wait(s, rec, st, today,
                                                       f"{role} expiry not posted")
        if bpx is None:
            itm = [r for r, fs in by_role.items() if any(float(f["price"]) > 0 for f in fs)]
            if itm:
                # Conservative: OPEXP is Alpaca's word, but booking it changes P&L by the
                # whole intrinsic; a human confirms.
                return await self._settlement_note(
                    s, rec, st, "mismatch",
                    f"booked {', '.join(itm)} in the money at {app_px:g} but Alpaca "
                    "expired every leg (no cash settlement)")
            st.update(status="confirmed", broker_px=None, adjustment=0.0,
                      at=_iso(self.clock.now()))
            rec["settlement"] = st
            s["reconciliation"] = rec
            await store.save(s)
            return
        updates, total = [], 0.0
        for role, fs in by_role.items():
            leg = legs[role]
            new = L.intrinsic(leg["right"], leg["strike"], bpx)
            xq = int(leg.get("exit_qty") or 0)
            shift = sum((new - float(f["price"])) * int(f["qty"]) for f in fs)
            if abs(shift) < 1e-9:
                continue
            for f in fs:
                f["price"] = new
            leg["exit_price"] = (float(leg["exit_price"]) * xq + shift) / xq
            before = float(leg.get("pnl") or 0)
            gross = L.leg_gross_pnl(leg["action"], leg["entry_price"], leg["exit_price"],
                                    int(leg["qty"]), self.p.multiplier)
            leg["pnl"] = round(gross - float(leg.get("fees") or 0), 2)
            total += leg["pnl"] - before
            updates.append((leg.get("trade_id"), leg["exit_price"], leg["pnl"]))
        total = round(total, 2)
        if updates:
            s["realized_pnl"] = round(float(s.get("realized_pnl") or 0) + total, 2)
        s["settlement_price"] = bpx
        st.update(status="adjusted" if updates else "confirmed", broker_px=bpx,
                  adjustment=total, at=_iso(self.clock.now()))
        st.pop("waiting", None)
        rec["settlement"] = st
        s["reconciliation"] = rec
        skipped = await store.adjust_closed_legs(s, updates)
        if skipped:
            # A leg's TradeRecord wasn't closed (e.g. the kill switch's): its P&L follows
            # the session but the record does not; say so in the audit.
            st["trade_records_not_closed"] = skipped
            await store.save(s)
        if updates:
            await self._log(
                f"{d}: settlement trued up to Alpaca's official XSP {bpx:g} (booked at "
                f"{app_px:g}): P&L {total:+,.2f}; realized now {s['realized_pnl']:+,.2f}",
                level="warning", category="action", data=st)

    async def _settlement_wait(self, s: dict, rec: dict, st: dict, today: date | None,
                               why: str) -> None:
        """Not all of Alpaca's rows are posted yet: stay provisional, retried next pass;
        alert once if still missing two TRADING days after the session (a Friday
        session is not overdue on Sunday)."""
        if today is None or st.get("waiting"):
            return
        d0 = s["session_date"]
        waited = sum(1 for i in range(1, (today - d0).days + 1)
                     if cal.is_trading_day(d0 + timedelta(days=i)))
        if waited < 2:
            return
        st["waiting"] = {"why": why, "alerted": today.isoformat()}
        rec["settlement"] = st
        s["reconciliation"] = rec
        await store.save(s)
        msg = (f"{s['session_date']}: settlement still not trued up after "
               f"{waited} trading days ({why}); booking kept")
        await self._log(msg, level="warning", category="action", data=st)
        await self._alert(f"{self._alert_prefix}_settlement", f"{self.p.ticker} fly: {msg}")

    async def _settlement_note(self, s: dict, rec: dict, st: dict, status: str,
                               why: str) -> None:
        """Can't true up from what Alpaca posted: keep the booking, say why and alert
        (once: the day leaves the provisional state, so no later pass revisits it)."""
        st.update(status=status, why=why, at=_iso(self.clock.now()))
        rec["settlement"] = st
        s["reconciliation"] = rec
        await store.save(s)
        msg = f"{s['session_date']}: settlement not trued up: {why}; booking kept, needs a human"
        await self._log(msg, level="error", category="action", data=st)
        await self._alert(f"{self._alert_prefix}_settlement", f"{self.p.ticker} fly: {msg}")

    async def _recover_stale_cash(self, s: dict) -> None:
        """XSP: book an unsettled earlier day from the index settlement value."""
        if s["status"] == "waiting":
            # A 09:45 wait whose day ended before a restart could resume it: no order was
            # ever sent, nothing to book.
            s.update(status="skipped", closed_time=self.clock.now(),
                     reason="entry wait interrupted by a restart; the day ended before it "
                            "resumed (no order was sent)")
            await store.save(s)
            await self._log(f"{s['session_date']}: {s['reason']}", level="warning")
            return
        if s["status"] == "error":
            # Book an interrupted day only once Alpaca confirms its fills.
            if not hasattr(self.ex, "check_positions") or s.get("mode") != "alpaca_paper":
                return
            legs_q = [l for l in s.get("legs") or [] if int(l.get("qty") or 0) > 0]
            if not legs_q or any(l.get("status") in ("pending", None) for l in legs_q):
                # The error hit during entry: the fly was never activated (no stops,
                # no TradeRecords), so settling it automatically would book wrong
                # P&L. Leave it to a human.
                await self._log(f"{s['session_date']}: error during entry; not booked "
                                "automatically, needs a human", level="warning")
                return
            issues = await self.ex.check_positions(self._expected_broker(s))
            if issues:
                await self._log(f"{s['session_date']}: error session still differs from "
                                f"Alpaca ({'; '.join(issues)}); needs a human",
                                level="warning")
                return
            s["reason"] = f"resolved after error ({s.get('reason') or ''})"
            s["status"] = "open"
            await self._log(
                f"{s['session_date']}: ERROR DAY AUTO-BOOKED: Alpaca's fills now match the "
                "session's; settling it at the settlement value. The halt the error set "
                "stays on until a human clears it.", level="warning", category="action",
                data={"session_date": str(s["session_date"]), "reason": s["reason"]})
        if s["status"] == "entering":
            await self._resume_entry(s)
        else:
            await self._detect_killed(s)
        if s["status"] != "open":
            return
        close_dt = self._session_close(s)
        px = await self.feed.settlement_price(self.p.ticker, s["session_date"],
                                              close_dt, self.clock.now())
        if px is None:
            await self._log(f"{s['session_date']}: open fly still unsettled; "
                            "settlement price unavailable, will retry", level="warning")
            return
        await self._apply_settlement(s, px)

    # ------------------------------------------------------------------ entry
    async def _prime(self, d: date, entry_dt: datetime) -> list[str]:
        """Best effort, ahead of entry: look up the 0DTE chain, subscribe the spot and,
        once a fresh spot arrives, the strikes around it (body +-band, both rights, and
        each wing +-band), so the 09:45 plan finds live quotes instead of subscribing
        then. Any failure is logged and entry subscribes on demand as before. Nothing
        here relaxes a freshness check."""
        p = self.p
        try:
            if not self.feed.data_ready():
                return []
            contracts = self._contracts.get(d)
            if contracts is None:
                contracts = await self.feed.contracts(p.ticker, d)
                if contracts is None:
                    return []
                self._contracts[d] = contracts
            if not contracts:
                return []
            await self.feed.subscribe([p.ticker])
            give_up = min(entry_dt, self.clock.now() + timedelta(seconds=p.prime_spot_wait_seconds))
            spot = None
            while True:
                spot = self.feed.spot(p.ticker)
                age = spot.age(self.clock.now()) if spot is not None else None
                if age is not None and age <= p.max_quote_age:
                    break
                if self.clock.now() >= give_up:
                    await self._log(f"{d}: quote priming skipped (no fresh {p.ticker} spot "
                                    f"by {self.clock.now():%H:%M:%S}); entry subscribes on demand")
                    return []
                await self.clock.sleep(1.0)
            body, _wings, _legs = self._fly_at(contracts, spot.price)
            if body is None:
                return []
            syms = self._band_symbols(contracts, body)
            await self.feed.subscribe(syms)
            await self._log(f"{d}: primed {len(syms)} {p.ticker} option quotes around body "
                            f"{body:g} (spot {spot.price:.2f}) ahead of the "
                            f"{p.entry_time:%H:%M} entry", data={"symbols": syms})
            return syms
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - priming must never block entry
            logger.warning("%s quote priming failed", p.ticker, exc_info=True)
            await self._log(f"{d}: quote priming failed ({exc!r}); entry subscribes on demand",
                            level="warning")
            return []

    def _fly_at(self, contracts: list, spot: float) -> tuple:
        """(body, wings, legs) for a fly centred on the listed strike nearest ``spot``
        (wing_width wings); legs carry the streamer and OCC symbols. (None, None, None)
        when the strikes aren't listed."""
        by_key = {(c.right, c.strike): c for c in contracts}
        calls = sorted(k for (r, k) in by_key if r == "C")
        puts = sorted(k for (r, k) in by_key if r == "P")
        body = L.select_body_strike(spot, sorted(set(calls) & set(puts)))
        wings = L.select_wings(body, self.p.wing_width, calls, puts) if body else None
        if body is None or wings is None:
            return None, None, None
        legs = L.build_fly(body, *wings)
        for leg in legs:
            c = by_key[(leg["right"], leg["strike"])]
            leg.update(symbol=c.symbol, occ=c.occ)
        return body, wings, legs

    def _band_symbols(self, contracts: list, body: float) -> list[str]:
        """The body +-prime_strike_band strikes (both rights) and the wings +-band."""
        band, w = self.p.prime_strike_band, self.p.wing_width
        return [c.symbol for c in contracts
                if abs(c.strike - body) <= band + L.EPS
                or (c.right == "C" and abs(c.strike - (body + w)) <= band + L.EPS)
                or (c.right == "P" and abs(c.strike - (body - w)) <= band + L.EPS)]

    async def _plan(self, d: date, close_dt: datetime) -> tuple[dict | None, str, bool]:
        """(plan, why_not, permanent). Permanent reasons skip the day immediately;
        the rest are re-checked every second until the entry cutoff (an unreadable fund
        snapshot: until the entry grace window ends)."""
        p = self.p
        now = self.clock.now()
        halt = await store.halt_reason(key=self.key)
        if halt:
            return None, f"halted until cleared: {halt}", True
        if not self.feed.data_ready():
            return None, "market data not ready", False
        contracts = self._contracts.get(d)
        if contracts is None:
            contracts = await self.feed.contracts(p.ticker, d)
            if contracts is None:
                return None, "0DTE option chain lookup failed", False
            self._contracts[d] = contracts
        if not contracts:
            return None, f"no 0DTE {p.ticker} expiry listed for {d}", True
        stops = [c.stops_trading_at for c in contracts if c.stops_trading_at]
        close_eff = min([close_dt] + [st.astimezone(ET) for st in stops])
        # Time left is measured at the signal (by the end of the grace window at the
        # latest): a worker started late is still held to it, but waiting out bad data
        # until the entry cutoff (user 2026-12-15) never turns into an "early close" skip.
        ref = min(now, datetime.combine(d, p.entry_time, tzinfo=ET)
                  + timedelta(seconds=p.entry_grace_seconds))
        mins_left = (close_eff - ref).total_seconds() / 60
        if mins_left < p.min_minutes_to_close:
            return None, (f"only {mins_left:.0f} min to the {close_eff:%H:%M} ET close "
                          f"(< min_minutes_to_close {p.min_minutes_to_close:.0f}; early "
                          f"close)"), True
        await self.feed.subscribe([p.ticker])
        spot = self.feed.spot(p.ticker)
        if spot is None:
            return None, f"no {p.ticker} spot", False
        age = spot.age(now)
        if age is None or age > p.max_quote_age:
            return None, f"{p.ticker} spot stale (age {age}s > {p.max_quote_age}s)", False
        body, wings, legs = self._fly_at(contracts, spot.price)
        if legs is None:
            return None, "no listed strikes for the body/wings", True
        await self.feed.subscribe([l["symbol"] for l in legs])
        quotes = {}
        for leg in legs:
            q = self.feed.quote(leg["symbol"])
            if q is None or not L.quote_valid(q.bid, q.ask):
                return None, f"no valid quote for {leg['role']} {leg['symbol']}", False
            if q.ask - q.bid > p.max_leg_spread + L.EPS:
                return None, (f"{leg['role']} spread {q.ask - q.bid:.2f} > max_leg_spread "
                              f"{p.max_leg_spread:.2f}"), False
            quotes[leg["role"]] = (q.bid, q.ask)
        mid_c, nat_c = L.combo_credits(quotes)
        cw, pw = L.wing_widths(body, *wings)
        if mid_c <= 0 or mid_c >= max(cw, pw):
            return None, f"implausible mid credit {mid_c:.2f} for {cw:g}/{pw:g} wings", False
        max_loss_est = L.max_loss_per_fly(cw, pw, nat_c, p.multiplier)
        fund = None
        if self.fund_fn is not None:
            f = await self.fund_fn(d)
            if f is None:
                return None, FUND_UNAVAILABLE, False
            equity = f.fund
            sz = L.size_from_position(f.position, f.fund, max_loss_est,
                                      max_daily_loss_per_contract=p.max_daily_loss_per_contract)
            fund = {"snapshot_date": f.snapshot_date.isoformat(), "equity": f.equity,
                    "percent": f.percent, "fund": f.fund, "position": f.position}
        else:
            equity = float(await self.equity_fn() or 0.0)
            sz = L.size_flies(equity, max_loss_est, capital_per_fly=p.capital_per_fly,
                              max_daily_loss_per_contract=p.max_daily_loss_per_contract)
        if sz.quantity == 0:
            return None, f"sizing: {sz.reason}", True
        from app.broker.account_mode import capped
        qty = capped("xsp_iron_fly", sz.quantity)   # the live cap, whatever sized it
        if qty < sz.quantity:
            logger.warning("XSP size capped: %d -> %d fly(s) (XSP_FLY_MAX_FLIES)", sz.quantity, qty)
        if qty < 1:
            return None, "sizing: the strategy's cap is 0 (XSP_FLY_MAX_FLIES)", True
        return {"spot": spot.price, "spot_age": age, "body": body, "wings": wings,
                "widths": (cw, pw), "legs": legs, "quotes": quotes, "mid_credit": mid_c,
                "natural_credit": nat_c, "max_loss_est": max_loss_est,
                "qty": qty, "sizing": sz.__dict__, "equity": equity,
                "fund": fund, "close": close_eff}, "", False

    async def _enter(self, d: date, close_dt: datetime,
                     waiting: dict | None = None, late: bool = False) -> dict | None:
        """The 09:45 signal: plan, wait out bad data or a stub (saved as a "waiting" row so
        a restart resumes it), then the entry. ``waiting``: that row, on a resume.
        ``late``: the trading calendar came back after the grace window."""
        entry_dt = datetime.combine(d, self.p.entry_time, tzinfo=ET)
        deadline = entry_dt + timedelta(seconds=self.p.entry_grace_seconds)
        if waiting is not None or late:
            # A resumed wait, or one the calendar held up: its own grace from now.
            deadline = max(deadline, self.clock.now()
                           + timedelta(seconds=self.p.entry_grace_seconds))
        row = waiting                         # the day's "waiting" row, once one is saved
        last = None
        stub_since = None
        stub_alerted = False
        fund_since: datetime | None = None    # the first failed fund read
        wait_alerted = waiting is not None    # alerted before the restart

        async def mark_waiting(kind: str, why: str) -> None:
            """Persist the wait once, before any order, so a restart resumes it."""
            nonlocal row
            if row is not None:
                return
            now = self.clock.now()
            try:
                row = await store.create_session(
                    self.key, d, status="waiting", reason=f"waiting: {why}",
                    mode=self.p.mode, ticker=self.p.ticker,
                    reconciliation={"entry_waiting": {"since": _iso(now), "kind": kind,
                                                      "why": why}})
                if row is None:               # another writer has today's row
                    row = await store.get_session(self.key, d)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retried on the next bad read
                logger.warning("%s saving the entry wait failed", self.p.ticker,
                               exc_info=True)
                row = None

        async def end_day(status: str, why: str) -> dict | None:
            """End the day with no order sent: on the waiting row if there is one."""
            if row is None:
                return await store.create_session(self.key, d, status=status, reason=why,
                                                  mode=self.p.mode, ticker=self.p.ticker)
            row.update(status=status, reason=why, closed_time=self.clock.now())
            await store.save(row)
            return row
        # Bad data at the signal (a stub, a missing quote, a wide leg, a stale spot) is
        # waited out, never skipped (user 2026-12-15): re-checked every second up to the
        # entry cutoff (min(15:00, close - 30 min): 12:30 on a half day). Only an unreadable fund snapshot
        # still skips at the end of the entry_grace_seconds window (user's choice).
        entry_cutoff = self._cutoff_for(d, close_dt)
        while True:
            if waiting is not None and self.clock.now() >= entry_cutoff:
                why = (f"not filled by the {entry_cutoff:%H:%M} ET entry cutoff: the entry "
                       "wait was interrupted by a restart and resumed after the cutoff (no "
                       "order sent)")
                s = await end_day("skipped", why)
                await self._log(f"{d}: entry ended unfilled ({why})", level="warning")
                await self._alert(f"{self._alert_prefix}_entry_wait",
                                  f"{self.p.ticker} fly: no entry today: {why}")
                return s
            from app.broker.account_mode import entries_block_reason
            if (block := entries_block_reason(self.key)):
                # Live: the morning account check failed (today's entry only), or a leftover
                # ENABLE_LIVE_ORDERS line or a bad setting (until fixed). The worker keeps running.
                s = await end_day("skipped", f"{block} (no order was sent)")
                await self._log(f"{d}: entry skipped ({s['reason']})", level="warning")
                return s
            if row is not None and await self._entries_paused():
                # Paused, stopped or killed mid-wait: nothing was sent; close the day.
                s = await end_day("skipped", "strategy paused during the entry wait (no "
                                  "order was sent)")
                await self._log(f"{d}: entry skipped ({s['reason']})")
                return s
            try:
                plan, why, permanent = await self._plan(d, close_dt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad read must not end the wait
                # A transient failure (a DB read, the chain or fund lookup, a subscribe)
                # is one more bad read: logged and retried next second, never a skip.
                logger.warning("%s entry plan failed", self.p.ticker, exc_info=True)
                plan, why, permanent = None, f"plan error: {exc!r}", False
            if plan:
                # Stub-at-signal guard (user 2026-12-10; never skips since 12-15): the fly's
                # natural must be within entry_max_natural_gap of its mid, or the first order
                # would sell at a stub price. Re-read and re-plan every second, with no order
                # sent, until the book is clean (then the first order goes at the fresh
                # natural) or the entry cutoff ends the day unfilled. A lasting stub alerts
                # once after entry_stub_wait_seconds.
                mid_c, nat_c = float(plan["mid_credit"]), float(plan["natural_credit"])
                gap = mid_c - nat_c
                if (self.p.entry_price_basis != "natural"     # it guards the natural price
                        or gap <= self.p.entry_max_natural_gap + L.EPS):
                    break
                now = self.clock.now()
                stub_since = stub_since or now
                waited = (now - stub_since).total_seconds()
                gap_note = (f"natural {nat_c:.2f} is {gap:.2f} below the mid {mid_c:.2f} "
                            f"(more than {self.p.entry_max_natural_gap:.2f}: a stub quote?)")
                if now >= entry_cutoff:
                    why = (f"not filled by the {entry_cutoff:%H:%M} ET entry "
                           f"cutoff: the book stayed stubbed from the signal ({gap_note}; "
                           f"{waited:.0f}s, no order sent)")
                    s = await end_day("skipped", why)
                    await self._log(f"{d}: entry ended unfilled ({why})", level="warning",
                                    data={"mid": mid_c, "natural": nat_c, "gap": round(gap, 4),
                                          "quotes": plan.get("quotes")})
                    await self._alert(f"{self._alert_prefix}_entry_stub",
                                      f"{self.p.ticker} fly: no entry today: {why}")
                    return s
                if not stub_alerted and waited >= self.p.entry_stub_wait_seconds - L.EPS:
                    stub_alerted = True
                    msg = (f"stub quote at the signal for {waited:.0f}s: {gap_note}; no order "
                           "sent, still re-reading every second until it clears")
                    await self._log(f"{d}: {msg}", level="warning",
                                    data={"mid": mid_c, "natural": nat_c, "gap": round(gap, 4),
                                          "quotes": plan.get("quotes")})
                    await self._alert(f"{self._alert_prefix}_entry_stub",
                                      f"{self.p.ticker} fly: {msg}")
                why = f"waiting for the stub to clear: {gap_note}"
                await mark_waiting("stub", why)
                if why != last:
                    await self._log(f"{d}: entry waiting ({why})")
                    last = why
                await self.clock.sleep(1.0)
                continue
            now = self.clock.now()
            fund_miss = why.endswith(FUND_UNAVAILABLE)
            if fund_miss:
                # The fund is read only once the quotes are clean, which can be after the
                # grace: it still gets its own grace window from its first failed read.
                fund_since = fund_since or now
            fund_deadline = max(deadline, (fund_since or now)
                                + timedelta(seconds=self.p.entry_grace_seconds))
            if permanent or now >= (fund_deadline if fund_miss else entry_cutoff):
                if fund_miss:
                    why = f"entry window closed: {why}"
                elif not permanent:
                    why = (f"not filled by the {entry_cutoff:%H:%M} ET entry "
                           f"cutoff: the signal's data never came clean (last: {why}; no "
                           "order sent)")
                s = await end_day("skipped", why)
                if not permanent and why.endswith(FUND_UNAVAILABLE):
                    await self._alert(f"{self._alert_prefix}_fund", why)
                await self._log(f"{d}: entry skipped ({why})")
                if not permanent and not fund_miss:
                    await self._alert(f"{self._alert_prefix}_entry_wait",
                                      f"{self.p.ticker} fly: no entry today: {why}")
                return s
            if not (permanent or fund_miss or wait_alerted) and now >= deadline:
                wait_alerted = True
                msg = (f"entry still waiting for clean data after "
                       f"{self.p.entry_grace_seconds:.0f}s ({why}); no order sent, re-checking "
                       "every second until the entry cutoff")
                await self._log(f"{d}: {msg}", level="warning")
                await self._alert(f"{self._alert_prefix}_entry_wait",
                                  f"{self.p.ticker} fly: {msg}")
            if not fund_miss:
                await mark_waiting("data", why)
            if why != last:
                await self._log(f"{d}: entry waiting ({why})")
                last = why
            await self.clock.sleep(1.0)

        self._last_miss = ""
        self._entry_stats = None
        plan["deadline"] = deadline
        legs = [dict(l, qty=0, exit_qty=0, status="pending") for l in plan["legs"]]
        rec = ({"fund": plan["fund"]} if plan.get("fund") else {})
        if row is not None and (row.get("reconciliation") or {}).get("account"):
            rec["account"] = row["reconciliation"]["account"]   # stamped when it began waiting
        if row is not None and (row.get("reconciliation") or {}).get("entry_waiting"):
            rec["entry_waiting"] = dict(row["reconciliation"]["entry_waiting"],
                                        cleared=_iso(self.clock.now()))
        from app.broker.account_mode import note_entry_sized
        # The quantity is fixed from here (re-plans during a wait re-apply the cap): a cap
        # change saved after this point applies from the next entry (ADR-0025).
        note_entry_sized(self.key, d)
        fields = dict(status="entering", reason="", mode=self.p.mode, ticker=self.p.ticker,
                      expiry=d, close_time=plan["close"], spot_at_entry=plan["spot"],
                      body_strike=plan["body"], contracts=plan["qty"],
                      mid_credit=plan["mid_credit"], legs=legs, fills=[], extra_pnl=0.0,
                      fees=0.0, reconciliation=rec or None)
        if row is None:
            s = await store.create_session(self.key, d, **fields)
            if s is None:   # another writer created today's row: never double-enter
                return await store.get_session(self.key, d)
        elif row.get("status") != "waiting" or not await store.claim_waiting(row["id"]):
            # Not ours to enter on: another writer (a pause, the kill switch, another
            # runner) changed the waiting row first. Never enter on it.
            return await store.get_session(self.key, d)
        else:
            s = row
            s.update(fields)
            await store.save(s)
        # Re-read the intent after claiming the day's row. A pause that raced the
        # entry plan can still stop the first order. Once it is sent we manage its
        # fills and their eventual exit through the normal recovery path.
        if await self._entries_paused():
            s.update(status="skipped", contracts=0, reason="strategy paused before entry",
                     closed_time=self.clock.now())
            await store.save(s)
            return s
        await self._log(
            f"{d}: ENTRY signal: spot {plan['spot']:.2f} -> body {plan['body']:g}, wings "
            f"{plan['wings'][0]:g}C/{plan['wings'][1]:g}P, x{plan['qty']}, mid credit "
            f"{plan['mid_credit']:.2f} (natural {plan['natural_credit']:.2f})",
            category="signal",
            data={k: v for k, v in plan.items() if k not in ("legs", "close", "deadline")}
            | {"legs": [(l["role"], l["strike"], l["symbol"]) for l in legs]})

        if self.ex.supports_combo:
            await self._enter_combo(s, plan)
        else:
            await self._enter_legged(s, plan)

        if s["status"] == "error":      # an unwind failed, or legs couldn't be completed
            if not any(int(l.get("qty") or 0) for l in s["legs"]):
                # Everything was unwound: the day's P&L (the unwind's) is known, so book it.
                s["contracts"] = 0
                s["closed_time"] = self.clock.now()
                s["realized_pnl"] = round(float(s["extra_pnl"]) - float(s["fees"]), 2)
                await store.save(s)
            return s
        qty = min(int(l["qty"]) for l in s["legs"])
        if qty == 0:
            s["status"] = "skipped" if s["status"] == "entering" else s["status"]
            s["reason"] = s.get("reason") or (
                ("entry not filled at the natural credit"
                 if self.p.entry_price_basis == "natural" else "entry not filled at the mid")
                if not self.p.max_entry_concession else
                f"entry not filled within {self.p.max_entry_concession:.2f} of mid")
            if self._last_miss:
                s["reason"] += f" (last attempt: {self._last_miss})"
            s["contracts"] = 0
            s["closed_time"] = self.clock.now()
            s["realized_pnl"] = round(float(s["extra_pnl"]) - float(s["fees"]), 2)
            await store.save(s)
            await self._log(f"{d}: no fly opened ({s['reason']})", level="warning",
                            data={"entry": getattr(self, "_entry_stats", None)})
            return s

        await self._activate(s)
        net = s["net_credit"]
        await self._log(
            f"{d}: ENTERED x{qty}: net credit {net:.2f} (mid {plan['mid_credit']:.2f}, "
            f"slippage {plan['mid_credit'] - net:+.2f}); max loss ${s['max_loss']:.0f}; "
            f"stops C {s['legs'][0]['stop_level']:.4f} / P {s['legs'][1]['stop_level']:.4f}",
            category="trade",
            data={"net_credit": net, "mid_credit": plan["mid_credit"],
                  "slippage_vs_mid": round(plan["mid_credit"] - net, 4),
                  "max_loss": s["max_loss"], "legs": s["legs"],
                  "entry": getattr(self, "_entry_stats", None)})
        return s

    async def _activate(self, s: dict) -> None:
        """Open every filled leg: a stop level per short, one open TradeRecord per leg,
        session 'open'. A balanced 4-leg fly also gets its net credit and max loss."""
        now = self.clock.now()
        filled = [l for l in s["legs"] if int(l.get("qty") or 0) > 0]
        for l in filled:
            if l.get("status") in (None, "pending"):
                l["status"] = "open"
            if l["action"] == "SELL":
                l["stop_level"] = round(L.stop_level(l["entry_price"], self.p.stop_mult), 4)
        qtys = {int(l["qty"]) for l in filled}
        s.update(status="open", contracts=min(qtys), entry_time=now)
        if len(filled) == len(s["legs"]) and len(qtys) == 1:
            net = L.net_credit({l["role"]: l["entry_price"] for l in filled})
            cw, pw = L.wing_widths(s["body_strike"], self._leg(s, "long_call")["strike"],
                                   self._leg(s, "long_put")["strike"])
            s.update(net_credit=round(net, 4), max_loss=round(
                L.max_loss_per_fly(cw, pw, net, self.p.multiplier) * min(qtys), 2))
        await store.finalize_entry(s, self.key, now)
        # A short whose broker stop (resting since its first fill) closed it during the
        # entry chase is done now that it has its TradeRecord.
        for l in filled:
            if l["status"] == "open" and int(l.get("exit_qty") or 0) >= int(l["qty"]):
                await self._finish_leg(s, l, "stopped", "stop")
                await self._log(f"STOPPED {l['role']} x{l['qty']} @ {float(l['exit_price']):.2f} "
                                "by its broker stop during the entry chase", category="trade")
        # Stops placed during the chase are adopted as they are (never a second one).
        await self._place_broker_stops(s)

    # ------------------------------------------------------------ broker-side stops
    @staticmethod
    def _broker_stop_working(leg: dict) -> bool:
        bs = leg.get("broker_stop") or {}
        return bs.get("status") == "working" and bool(bs.get("order_id"))

    async def _place_broker_stops(self, s: dict) -> None:
        """One Alpaca buy_to_close STOP-LIMIT DAY order per open short leg: triggered
        broker_stop_offset below its stop level, limit at the stop level plus the app's
        stop-close cap (see ``_broker_stop_prices``)."""
        if (not self.p.broker_stops or not hasattr(self.ex, "place_stop")
                or s.get("mode") != "alpaca_paper" or s["status"] != "open"):
            return
        for leg in self._legs_open(s):
            if leg["action"] == "SELL" and leg["status"] == "open" and not leg.get("broker_stop"):
                await self._place_broker_stop(s, leg)
                if s["status"] == "error":
                    return

    async def _place_broker_stop(self, s: dict, leg: dict) -> None:
        """Place (or, after a stub pause, re-place) one leg's broker stop. A rejection
        leaves the app's own stop watching the leg (alerted). An unknown result (5xx /
        transport error: it may be resting) never halts: the stop is recorded
        "unresolved" with its client ref, alerted once per leg, and looked up by that ref
        (``_resolve_broker_stop``) while the app's own stop keeps watching the leg."""
        qty = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
        price, limit = self._broker_stop_prices(leg)
        if qty < 1 or price <= 0:
            return
        history = list((leg.get("broker_stop") or {}).get("history") or [])
        prev = leg.get("broker_stop") or {}
        if prev.get("order_id") or prev.get("ref"):
            history.append({k: prev.get(k) for k in
                            ("order_id", "ref", "status", "recorded", "pause_reason")})
        res = await self.ex.place_stop(leg, qty, price, limit)
        if res.status == "placed":
            leg["broker_stop"] = {"order_id": res.order_id, "stop_price": price,
                                  "limit_price": limit, "qty": qty,
                                  "recorded": 0, "notional": 0.0, "status": "working",
                                  "placed_at": _iso(self.clock.now()), "history": history}
            await store.save(s)
            await self._log(
                f"broker stop {'re-' if history else ''}placed for {leg['role']}: buy_to_close "
                f"x{qty} STOP {price:.2f} LIMIT {limit:.2f} (stop level "
                f"{leg['stop_level']:.4f} - {self.p.broker_stop_offset:.2f}; limit capped "
                f"+{limit - float(leg['stop_level']):.2f})", category="trade",
                data={k: v for k, v in leg["broker_stop"].items() if k != "history"})
        elif res.status == "unknown":
            leg["broker_stop"] = {"status": "unresolved", "ref": res.ref or None,
                                  "stop_price": price, "limit_price": limit, "qty": qty,
                                  "since": _iso(self.clock.now()), "detail": res.detail,
                                  "history": history}
            first = not leg.get("broker_stop_unknown_alerted")
            leg["broker_stop_unknown_alerted"] = True
            await store.save(s)
            msg = (f"broker stop for {leg['role']} state unknown ({res.detail}); looking it "
                   f"up by its client id (ref {res.ref or 'none'}); the app's own stop is "
                   "watching this leg meanwhile")
            await self._log(msg, level="error")
            if first:
                await self._alert(f"{self._alert_prefix}_broker_stop", f"{self.p.ticker} fly: {msg}")
        else:
            leg["broker_stop"] = {"status": "rejected", "detail": res.detail, "history": history}
            await store.save(s)
            msg = (f"broker stop for {leg['role']} rejected ({res.detail}); the app's own "
                   "stop is watching this leg")
            await self._log(msg, level="error")
            await self._alert(f"{self._alert_prefix}_broker_stop", f"{self.p.ticker} fly: {msg}")

    async def _resolve_broker_stop(self, s: dict, leg: dict, *, restart: bool = False) -> str:
        """An "unresolved" broker stop (unknown placement): look it up by its client ref.
        - Found open: adopted (read back at once like any broker stop).
        - Found terminal: a fill is booked; with no fill it never rested, so it counts as
          not placed (a restart sweep that cancelled it leads to a fresh stop).
        - Not found: not placed. From broker_stop_retry_seconds after the unknown result
          (at once on a restart, whose check has just swept the day's symbols) the app's
          open orders on the short are read: none = a new stop with a new client id;
          exactly one whose body matches this stop = it is the stop, adopted by id;
          anything else = never a second stop (two working orders halt).
        Returns "adopted" | "missing" | "replaced" | "pending" | "booked" | "error"."""
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, filled_qty, status_of
        bs = leg.get("broker_stop") or {}
        if bs.get("status") != "unresolved":
            return "none"
        bs["lookups"] = int(bs.get("lookups") or 0) + 1
        kind, o = ("missing", None)
        if bs.get("ref"):
            kind, o = await self.ex.find_order(bs["ref"])
        if kind == "error":
            return "pending"                      # a failed lookup proves nothing
        if kind == "found" and o and o.get("id"):
            if status_of(o) not in TERMINAL:
                return await self._adopt_broker_stop(s, leg, o, check_duplicates=not restart)
            if filled_qty(o):
                return "booked" if await self._settle_terminal_stop(s, leg, o) else "error"
            bs["ended"] = status_of(o)            # never rested: treat as not placed
        now = self.clock.now()
        since = datetime.fromisoformat(bs["since"]) if bs.get("since") else now
        age = (now - since).total_seconds()
        if age >= self.p.broker_stop_lookup_seconds - 1e-9 and not bs.get("not_found"):
            bs["not_found"] = _iso(now)
            await store.save(s)
            await self._log(f"broker stop for {leg['role']} (ref {bs.get('ref')}) not found after "
                            f"{age:.0f}s: treated as not placed; the app's own stop is in "
                            "charge", level="warning")
        if not restart and age < self.p.broker_stop_retry_seconds - 1e-9:
            return "missing"
        try:
            resting = await self.ex.orders_on(leg, open_only=True)
        except Exception as exc:  # noqa: BLE001 - can't confirm the leg is clear: wait
            logger.warning("broker stop re-place for %s deferred: %r", leg["role"], exc)
            return "pending"
        if len(resting) > 1:
            await self._fatal(s, f"two working orders on {leg['role']}: "
                                 f"{[str(r['id']) for r in resting]} (unresolved broker stop "
                                 f"ref {bs.get('ref')})", leg=leg)
            return "error"
        if resting:
            if self._matches_stop(resting[0], bs):
                # The stop landed but its client id lookup misses: it is this order.
                return await self._adopt_broker_stop(s, leg, resting[0], check_duplicates=False)
            if bs.get("blocked_by") != [str(resting[0]["id"])]:
                bs["blocked_by"] = [str(resting[0]["id"])]
                await store.save(s)
                await self._log(f"broker stop for {leg['role']} not re-placed: app order "
                                f"{resting[0]['id']} (not this stop) rests on the leg",
                                level="warning")
            return "pending"
        await self._place_broker_stop(s, leg)
        return "replaced"

    async def _settle_terminal_stop(self, s: dict, leg: dict, o: dict) -> bool:
        """An unresolved stop found terminal WITH a fill (whole or partial): book the
        fill and record the stop as that ended order, so it is never looked up or booked
        again. Any remainder stays with the app's own stop (not re-placed)."""
        from app.strategies.iron_fly.alpaca_executor import _f, filled_qty, status_of
        if not await self._book_unseen_fill(s, leg, o, "broker stop"):
            return False
        bs = leg.get("broker_stop") or {}
        n = filled_qty(o)
        leg["broker_stop"] = {"order_id": str(o["id"]), "stop_price": bs.get("stop_price"),
                              "limit_price": bs.get("limit_price"), "qty": bs.get("qty"),
                              "recorded": n, "notional": abs(_f(o.get("filled_avg_price")) or 0) * n,
                              "status": status_of(o), "ref": bs.get("ref"),
                              "resolved": _iso(self.clock.now()),
                              "history": list(bs.get("history") or [])}
        await store.save(s)
        return True

    async def _sweep_old_refs(self, s: dict, leg: dict) -> bool:
        """A short whose stop history still has unsettled old placements: cancel
        (confirmed) every app order on the contract except the current working stop and
        book any fill on them, so a stale buy-to-close can't outlive the leg. False =
        not done (orders unreadable: retry; or halted on an unconfirmed cancel)."""
        if not self._old_stop_refs(leg):
            return True
        bs = leg.get("broker_stop") or {}
        keep = {str(bs["order_id"])} if self._broker_stop_working(leg) else set()
        finals, list_error, stuck = await self.ex.sweep_leg(leg, keep=keep)
        if list_error:
            await self._log(f"{leg['role']}: can't list Alpaca orders to clear old broker "
                            f"stops ({list_error}); retrying", level="error")
            return False
        if stuck:
            await self._fatal(s, f"old orders on {leg['role']} still working after cancel: {stuck}",
                              leg=leg)
            return False
        if not await self._book_finals(s, leg, finals, "old broker stop"):
            return False
        for h in bs.get("history") or []:
            if h.get("ref") and h.get("status") == "unresolved" and not h.get("settled"):
                h["settled"] = "swept"
        await store.save(s)
        if finals:
            await self._log(f"cancelled {len(finals)} old order(s) on {leg['role']}", level="warning")
        return True

    @staticmethod
    def _matches_stop(o: dict, bs: dict) -> bool:
        """``o`` is the broker stop ``bs`` describes: a buy_to_close STOP-LIMIT of the
        same quantity at the same trigger and limit."""
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        intent = o.get("position_intent")
        return (str(o.get("type") or "").lower() == "stop_limit"
                and str(o.get("side") or "").lower() == "buy"
                and (intent is None or intent == "buy_to_close")
                and num(o.get("qty")) == float(bs.get("qty") or 0)
                and num(o.get("stop_price")) is not None
                and abs(num(o.get("stop_price")) - float(bs.get("stop_price") or 0)) < 1e-6
                and num(o.get("limit_price")) is not None
                and abs(num(o.get("limit_price")) - float(bs.get("limit_price") or 0)) < 1e-6)

    async def _adopt_broker_stop(self, s: dict, leg: dict, o: dict, *,
                                 check_duplicates: bool = True) -> str:
        """Adopt the order an unknown placement turned out to be as the leg's broker stop.
        A second working app order on the same short is unsafe (two stops could close it
        twice): that halts."""
        bs = leg["broker_stop"]
        oid = str(o["id"])
        if check_duplicates:
            try:
                resting = await self.ex.orders_on(leg, open_only=True)
            except Exception as exc:  # noqa: BLE001 - adopt once the leg can be checked
                logger.warning("broker stop adoption for %s deferred: %r", leg["role"], exc)
                return "pending"
            others = [str(r["id"]) for r in resting if str(r["id"]) != oid]
            if others:
                await self._fatal(s, f"two working orders on {leg['role']}: adopted broker stop "
                                     f"{oid} and {others}", leg=leg)
                return "error"
        leg["broker_stop"] = {"order_id": oid, "stop_price": bs.get("stop_price"),
                              "limit_price": bs.get("limit_price"), "qty": bs.get("qty"),
                              "recorded": 0, "notional": 0.0, "status": "working",
                              "placed_at": bs.get("since"), "ref": bs.get("ref"),
                              "adopted": _iso(self.clock.now()),
                              "history": list(bs.get("history") or [])}
        await store.save(s)
        await self._log(f"broker stop for {leg['role']} found (ref {bs.get('ref')}): adopted "
                        f"order {oid}", category="trade")
        await self._sync_broker_stop(s, leg)
        return "adopted"

    async def _book_unseen_fill(self, s: dict, leg: dict, o: dict, what: str) -> bool:
        """Book a buy-to-close fill on this short that the session never recorded (an
        unseen or swept broker stop) at Alpaca's price. False (halted) when it can't be
        booked safely: no price, or more bought back than the leg holds."""
        from app.strategies.iron_fly.alpaca_executor import _f, filled_qty
        oid = str(o.get("id") or "")
        if oid in {str(f.get("order_id")) for f in s.get("fills") or [] if f.get("order_id")}:
            return True
        n, px = filled_qty(o), _f(o.get("filled_avg_price"))
        if n <= 0:
            return True
        open_qty = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
        if str(o.get("side") or "buy").lower() != "buy" or px is None or n > open_qty:
            await self._fatal(s, f"{what} order {oid} on {leg['role']} filled {n} "
                                 f"@ {o.get('filled_avg_price')} but the leg has {open_qty} "
                                 "open; reconcile by hand", leg=leg)
            return False
        self._record_fill(s, leg, "BUY", n, abs(px), None, "stop", order_id=oid)
        self._add_exit(leg, n, abs(px), by_order=True)
        leg.setdefault("stop_triggered_at", _iso(self.clock.now()))
        if int(leg.get("exit_qty") or 0) >= int(leg["qty"]) and leg["status"] in ("open", "stopping"):
            await self._finish_leg(s, leg, "stopped", "stop")
            bs = leg.get("broker_stop") or {}
            if self._broker_stop_working(leg) and str(bs.get("order_id")) != oid:
                # The leg is closed: a different broker stop must not stay live on it.
                from app.strategies.iron_fly.alpaca_executor import TERMINAL, filled_qty, status_of
                final = await self.ex.cancel_order_confirmed(str(bs["order_id"]))
                if final is None or status_of(final) not in TERMINAL or \
                        filled_qty(final) > int(bs.get("recorded") or 0):
                    await self._fatal(s, f"{leg['role']} closed by unseen order {oid} while broker "
                                         f"stop {bs['order_id']} is "
                                         f"{status_of(final) if final else 'unreadable'} "
                                         f"(filled {filled_qty(final) if final else '?'}); "
                                         "reconcile by hand", leg=leg)
                    return False
                bs["status"] = status_of(final)
        await store.save(s)
        msg = (f"booked an unseen fill on {leg['role']}: {what} order {oid} bought {n} @ "
               f"{abs(px):.2f} at Alpaca")
        await self._log(msg, level="warning", category="trade")
        await self._alert(f"{self._alert_prefix}_broker_stop", f"{self.p.ticker} fly: {msg}")
        return True

    async def _book_finals(self, s: dict, leg: dict, finals: list[dict], what: str) -> bool:
        """Book any fill on orders a sweep just cancelled (a fill can land first)."""
        for o in finals:
            if not await self._book_unseen_fill(s, leg, o, what):
                return False
        return True

    async def _short_position_ok(self, s: dict, leg: dict) -> bool:
        """Before the app sends its own close for a short that has had a broker stop:
        Alpaca's actual position in the contract must be at least as short as the session
        expects. If it is already smaller, something bought it back unseen (a hidden
        broker stop): never close it again. The missing fills are booked when they can be
        identified from the app's orders on the symbol, else the strategy halts. A failed
        read sends nothing this tick (retried next tick, alerted once). True = safe."""
        if not leg.get("broker_stop") or not hasattr(self.ex, "position_of"):
            return True
        if not await self._sweep_old_refs(s, leg):
            return False                          # retried next tick (or halted)
        key = (s.get("session_date"), leg["role"], "position")
        want = -(int(leg["qty"]) - int(leg.get("exit_qty") or 0))
        try:
            held = await self.ex.position_of(leg)
            unseen = None
            if held > want:
                known = {str(f.get("order_id")) for f in s.get("fills") or [] if f.get("order_id")}
                unseen = [o for o in await self.ex.orders_on(leg, open_only=False)
                          if str(o.get("side") or "").lower() == "buy"
                          and int(float(o.get("filled_qty") or 0)) > 0
                          and str(o["id"]) not in known]
        except Exception as exc:  # noqa: BLE001 - unreadable: send nothing this tick
            if key not in self._reject_alerted:
                self._reject_alerted.add(key)
                msg = (f"{leg['role']}: Alpaca position unreadable before the app's close "
                       f"({type(exc).__name__}: {exc}); not closing until it reads")
                await self._log(msg, level="error")
                await self._alert(f"{self._alert_prefix}_broker_stop", f"{self.p.ticker} fly: {msg}")
            return False
        self._reject_alerted.discard(key)
        if held <= want:
            return True
        got = sum(int(float(o.get("filled_qty") or 0)) for o in unseen)
        if got != held - want:
            await self._fatal(s, f"{leg['role']}: Alpaca holds {held:+d} but the session expects "
                                 f"{want:+d}; unbooked buy fills {[o['id'] for o in unseen]} "
                                 f"cover {got}; not closing it again", leg=leg)
            return False
        if not await self._book_finals(s, leg, unseen, "unseen"):
            return False
        return int(leg.get("exit_qty") or 0) < int(leg["qty"])

    @staticmethod
    def _old_stop_refs(leg: dict) -> list[str]:
        """Refs of earlier unresolved placements of this leg's stop still to be settled."""
        bs = leg.get("broker_stop") or {}
        return [h["ref"] for h in bs.get("history") or []
                if h.get("ref") and h.get("status") == "unresolved" and not h.get("settled")
                and h["ref"] != bs.get("ref")]

    async def _check_old_stop_refs(self, s: dict, leg: dict) -> None:
        """Earlier unresolved placements of this leg's stop (kept in its history) are
        looked up until the leg closes: one that turns up open is cancelled (confirmed),
        a fill on it is booked (or halts)."""
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, status_of
        bs = leg.get("broker_stop") or {}
        for h in bs.get("history") or []:
            if not h.get("ref") or h.get("status") != "unresolved" or h.get("settled"):
                continue
            if h["ref"] == bs.get("ref"):
                continue
            kind, o = await self.ex.find_order(h["ref"])
            if kind != "found" or not o or not o.get("id"):
                continue
            if str(o["id"]) == str(bs.get("order_id") or ""):
                # Adopted by its body under a later ref: it IS the current broker stop.
                h["settled"] = "adopted"
                await store.save(s)
                continue
            if status_of(o) not in TERMINAL:
                o = await self.ex.cancel_order_confirmed(str(o["id"])) or o
                if status_of(o) not in TERMINAL:
                    await self._fatal(s, f"old broker stop {o['id']} for {leg['role']} still "
                                         "working after cancel", leg=leg)
                    return
                await self._log(f"cancelled an old broker stop {o['id']} (ref {h['ref']}) that "
                                f"turned up on {leg['role']}", level="warning")
            h["settled"] = status_of(o)
            if not await self._book_unseen_fill(s, leg, o, "old broker stop"):
                return
            await store.save(s)

    def _broker_stop_prices(self, leg: dict) -> tuple[float, float]:
        """(trigger, limit) for a short's broker stop. trigger = stop level -
        broker_stop_offset, rounded down; limit = stop level + max(stop_close_cap_abs,
        stop_close_cap_pct x stop level), rounded up: the same cap the app's own stop
        close uses, so a stub offer that triggers the order can't fill it far beyond the
        stop. A gap past the limit leaves it unfilled and the app's backstop takes over.

        Each price is rounded on its own option tick (XSP: $0.01 under $3.00, $0.05 from
        $3.00), so a trigger and limit straddling $3.00 each get the right step. On a
        tick coarser than the penny (XSP's nickel) the limit rounds DOWN, like the XSP
        stop close's ``cap_rounding="down"``: it is never above the cap. On a penny tick
        the trigger rounds down and the limit up to the penny."""
        from app.strategies.iron_fly.alpaca_executor import option_tick
        level = float(leg["stop_level"])
        raw = level - self.p.broker_stop_offset
        trigger = L.round_to_tick(raw, option_tick(raw, self.p.ticker), "down")
        raw_lim = level + max(self.p.stop_close_cap_abs, self.p.stop_close_cap_pct * level)
        lim_tick = option_tick(raw_lim, self.p.ticker)
        limit = L.round_to_tick(raw_lim, lim_tick, "down" if lim_tick > self.p.tick + 1e-9 else "up")
        return trigger, limit

    def _stub_quote(self, q, leg: dict) -> str | None:
        """Why the short's live quote near its broker-stop trigger looks stubby (wide or
        one-sided), else None. A stub offer can trigger the stop-limit on a move that
        never happened; the limit keeps it from paying the stub, but the leg would still
        be closed early, so the stop is pulled until the book is sane. No quote / a stale
        quote is NOT a reason: when the app is blind the broker stop is the protection."""
        bs = leg.get("broker_stop") or {}
        if q is None or q.ask is None or q.ask <= 0 or not bs.get("stop_price"):
            return None
        if q.ask < self.p.stop_held_near_fraction * float(bs["stop_price"]):
            return None                                # far from the trigger: no risk
        if q.bid is None or q.bid <= 0:
            return f"one-sided quote (ask {q.ask:.2f}, no bid)"
        spread = q.ask - q.bid
        mid = (q.ask + q.bid) / 2
        if spread > max(self.p.stop_max_spread_abs, self.p.stop_max_spread_pct * mid) + 1e-9:
            return f"wide quote {q.bid:.2f}/{q.ask:.2f}"
        return None

    async def _maybe_resume_broker_stop(self, s: dict, leg: dict, q) -> None:
        """Re-place a paused broker stop once the quote has been healthy (two-sided,
        sane spread, fresh) for broker_stop_resume_seconds."""
        key = (s.get("session_date"), leg["role"], "resume")
        now = self.clock.now()
        healthy = (q is not None and L.quote_valid(q.bid, q.ask) and q.bid > 0
                   and (q.age(now) or 0) <= self.p.stop_max_quote_age
                   and self._stub_quote(q, leg) is None
                   and q.ask < float(leg["stop_level"]))      # not already at the stop
        if not healthy:
            self._backstop_since.pop(key, None)
            return
        since = self._backstop_since.setdefault(key, now)
        if (now - since).total_seconds() >= self.p.broker_stop_resume_seconds - 1e-9:
            self._backstop_since.pop(key, None)
            await self._place_broker_stop(s, leg)

    def _stream_saw_stop_change(self, leg: dict) -> str | None:
        """The trade stream (the shadow listener, read-only) has an event for this leg's
        resting broker stop that the runner hasn't booked: a fill beyond what's recorded,
        or a terminal status. Then the stop is read back now (REST, authoritative), not
        at the next broker_stop_poll_seconds. Returns what it saw, or None. Never acts
        on the stream's data itself."""
        bs = leg.get("broker_stop") or {}
        if bs.get("status") != "working" or not bs.get("order_id"):
            return None
        try:
            from app.broker import trade_stream
            ts = trade_stream.current()
            snap = ts.snapshots.get(str(bs["order_id"])) if ts is not None else None
        except Exception:  # noqa: BLE001 - the stream is an accelerator only
            return None
        if not snap:
            return None
        o = snap.get("order") or {}
        try:
            filled = int(float(o.get("filled_qty") or 0))
        except (TypeError, ValueError):
            filled = 0
        if filled > int(bs.get("recorded") or 0):
            return f"filled {filled}"
        status = str(o.get("status") or "")
        if status in ("canceled", "expired", "rejected", "done_for_day", "replaced"):
            return status
        return None

    async def _sync_broker_stop(self, s: dict, leg: dict) -> str:
        """Read a resting broker stop back from Alpaca and book any new fill at Alpaca's
        price. Returns its status (working / filled / canceled / expired / ... /
        unreadable)."""
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, _f, filled_qty, status_of
        bs = leg.get("broker_stop") or {}
        if bs.get("status") != "working":
            return bs.get("status") or "none"
        o = await self.ex.read_order(bs["order_id"])
        if o is None:
            return "unreadable"
        n, avg = filled_qty(o), _f(o.get("filled_avg_price"))
        new = n - int(bs.get("recorded") or 0)
        if new > 0:
            if avg is None:
                await self._fatal(s, f"broker stop {bs['order_id']} for {leg['role']} filled "
                                     f"{n} without a price", leg=leg)
                return "error"
            total = abs(avg) * n
            px = (total - float(bs.get("notional") or 0.0)) / new
            self._record_fill(s, leg, "BUY", new, px, None, "stop", order_id=bs["order_id"])
            self._add_exit(leg, new, px, by_order=True)
            bs["recorded"], bs["notional"] = n, total
            leg.setdefault("stop_triggered_at", _iso(self.clock.now()))
        st = status_of(o)
        if st in TERMINAL:
            bs["status"] = st
        if int(leg.get("exit_qty") or 0) >= int(leg["qty"]) and leg["status"] in ("open", "stopping"):
            await self._finish_leg(s, leg, "stopped", "stop")
            px = float(leg["exit_price"])
            await self._log(
                f"STOPPED {leg['role']} x{leg['qty']} @ {px:.2f} by the broker stop "
                f"(STOP {bs.get('stop_price')}, stop level {leg['stop_level']:.4f}, slippage vs "
                f"stop level {px - leg['stop_level']:+.2f}); leg P&L ${leg['pnl']:.2f}. Other "
                "legs unchanged.", category="trade",
                data={"role": leg["role"], "fill": px, "stop_level": leg["stop_level"],
                      "broker_stop": dict(bs), "pnl": leg["pnl"]})
            # Old unresolved placements of this stop must not outlive the leg.
            if self._old_stop_refs(leg):
                await self._sweep_old_refs(s, leg)
        elif st in TERMINAL and st != "filled" and not bs.get("retiring"):
            left = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
            if st == "expired" and s.get("close_time") and self.clock.now() >= s["close_time"]:
                # The DAY stop lapsing at the bell is the normal end of its day, not a
                # problem: the leg is held to settlement / broker expiry as designed.
                await self._log(f"broker stop for {leg['role']} expired at the close (DAY "
                                f"order) with {left} still open; held to settlement")
            else:
                msg = (f"broker stop for {leg['role']} ended {st} with {left} still open; "
                       "the app's own stop takes over")
                await self._log(msg, level="warning")
                await self._alert(f"{self._alert_prefix}_broker_stop",
                                  f"{self.p.ticker} fly: {msg}")
        if new > 0 or st in TERMINAL:
            await store.save(s)
        return bs["status"]

    async def _retire_broker_stop(self, s: dict, leg: dict, *, pause: str | None = None) -> bool:
        """Before the app closes a short itself: cancel its resting broker stop (confirmed)
        and book any fill that landed meanwhile, so the two can never both close it.
        False if the leg can't be closed yet: halted when a stop can't be confirmed gone,
        or (no halt, retry next tick) when an unresolved stop's leg can't be checked. An
        "unresolved" stop (unknown placement) goes through ``_settle_unresolved``."""
        if (leg.get("broker_stop") or {}).get("status") == "unresolved":
            if not await self._settle_unresolved(s, leg):
                return False
        if not self._broker_stop_working(leg):
            return True
        bs = leg["broker_stop"]
        bs["retiring"] = True
        await self.ex.cancel_order_confirmed(bs["order_id"])
        await self._sync_broker_stop(s, leg)
        if s["status"] == "error":
            return False
        if bs.get("status") == "working":
            await self._fatal(s, f"broker stop {bs['order_id']} for {leg['role']} still working "
                                 "after cancel", leg=leg)
            return False
        if pause and leg["status"] in ("open", "stopping") and bs.get("status") == "canceled":
            bs["status"], bs["pause_reason"] = "paused", pause
        await store.save(s)
        return True

    async def _settle_unresolved(self, s: dict, leg: dict) -> bool:
        """Before the app closes a short whose broker stop is unresolved. The ref lookup
        adopts the stop if Alpaca has it open (the caller then cancels it like any working
        stop) and books a fill if it already filled. Every OTHER app order resting on the
        short is then cancelled (confirmed) and any fill on them is booked, so a stop that
        landed unseen can never close the leg a second time. Returns False to retry next
        tick when the orders can't be listed (transient, no halt); halts only when a
        cancel can't be confirmed."""
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, filled_qty, status_of
        bs = leg["broker_stop"]
        kind, o = ("missing", None)
        if bs.get("ref"):
            kind, o = await self.ex.find_order(bs["ref"])
        keep: set = set()
        if kind == "found" and o and o.get("id"):
            if status_of(o) not in TERMINAL:
                if await self._adopt_broker_stop(s, leg, o, check_duplicates=False) != "adopted":
                    return False
                keep = {str(o["id"])}
            elif filled_qty(o) and not await self._settle_terminal_stop(s, leg, o):
                return False
        finals, list_error, stuck = await self.ex.sweep_leg(leg, keep=keep)
        if list_error:
            key = (s.get("session_date"), leg["role"], "sweep")
            if key not in self._reject_alerted:
                self._reject_alerted.add(key)
                msg = (f"{leg['role']}: can't list Alpaca orders before the app's close "
                       f"({list_error}); retrying, not closing yet")
                await self._log(msg, level="error")
                await self._alert(f"{self._alert_prefix}_broker_stop", f"{self.p.ticker} fly: {msg}")
            return False
        if stuck:
            await self._fatal(s, f"orders on {leg['role']} still working after cancel: {stuck}",
                              leg=leg)
            return False
        if not await self._book_finals(s, leg, finals, "swept"):
            return False
        if not keep and (leg.get("broker_stop") or {}).get("status") == "unresolved":
            leg["broker_stop"]["status"], leg["broker_stop"]["swept"] = "not_placed", len(finals)
        await store.save(s)
        if finals:
            await self._log(f"cancelled {len(finals)} app order(s) resting on {leg['role']} "
                            "before the app's close", level="warning")
        return True

    def _leg(self, s: dict, role: str) -> dict:
        return next(l for l in s["legs"] if l["role"] == role)

    def _add_entry(self, leg: dict, qty: int, price: float, mid: float | None) -> None:
        q0 = int(leg.get("qty") or 0)
        leg["entry_price"] = ((float(leg.get("entry_price") or 0) * q0 + price * qty)
                              / (q0 + qty))
        if mid is not None:
            leg["mid_at_entry"] = ((float(leg.get("mid_at_entry") or mid) * q0 + mid * qty)
                                   / (q0 + qty))
        leg["qty"] = q0 + qty

    def _quotes_for(self, legs: list[dict], max_age: float | None = None) -> dict | None:
        return self._fresh_quotes(legs, max_age)[0]

    def _fresh_quotes(self, legs: list[dict], max_age: float | None = None,
                      max_spread: float | None = None) -> tuple[dict | None, str]:
        """((bid, ask) per role, "") or (None, why): a leg with no valid quote, or (with
        ``max_age``) a quote older than that, or (with ``max_spread``) wider than that."""
        out = {}
        now = self.clock.now()
        for l in legs:
            q = self.feed.quote(l["symbol"])
            if q is None or not L.quote_valid(q.bid, q.ask):
                return None, f"no quote for {l['symbol']}"
            if max_age is not None:
                age = q.age(now)
                if age is None or age > max_age:
                    return None, f"stale quote for {l['symbol']} (age {age}s > {max_age:g}s)"
            if max_spread is not None and q.ask - q.bid > max_spread + L.EPS:
                return None, (f"{l['role']} spread {q.ask - q.bid:.2f} > max_leg_spread "
                              f"{max_spread:.2f}")
            out[l["role"]] = (q.bid, q.ask)
        return out, ""

    def _chase_guard(self, s: dict, stale_since: datetime | None
                     ) -> tuple[str | None, datetime | None]:
        """While the entry rests for its unfilled remainder, protect the flies already
        filled (they have no stop level, broker stop or app monitoring until activation).
        Returns (why the chase must end, or None; when the filled legs' quotes went stale).
        Ends it on: a filled short at or over 1.5x its average entry on a quote a stop may
        act on (``_manage`` then confirms and stops it), the filled flies' mark-to-market
        at or past the daily-loss limit, or their quotes stale for entry_chase_stale_seconds
        (activation places the broker stops, so the app is never blind without them)."""
        p = self.p
        now = self.clock.now()
        filled = [l for l in s["legs"] if int(l.get("qty") or 0) > 0]
        if not filled:
            return None, None
        marks: dict[str, float] = {}
        stale = []
        for l in filled:
            q = self.feed.quote(l["symbol"])
            age = q.age(now) if q is not None else None
            if q is None or age is None or age > p.stop_max_quote_age \
                    or not L.quote_valid(q.bid, q.ask):
                stale.append(l["role"])
                continue
            marks[l["role"]] = L.mid(q.bid, q.ask)
            if l["action"] == "SELL":
                level = L.stop_level(float(l["entry_price"]), p.stop_mult)
                if L.stop_check(q.bid, q.ask, age, level, p.stop_trigger,
                                max_age=p.stop_max_quote_age,
                                max_spread_abs=p.stop_max_spread_abs,
                                max_spread_pct=p.stop_max_spread_pct)[0]:
                    return (f"{l['role']} at/over its stop {level:.2f} (bid {q.bid:.2f} / ask "
                            f"{q.ask:.2f})"), stale_since
        if stale:
            stale_since = stale_since or now
            gone = (now - stale_since).total_seconds()
            if gone >= p.entry_chase_stale_seconds - L.EPS:
                return (f"quotes for {', '.join(stale)} stale for {gone:.0f}s"), stale_since
            return None, stale_since
        mtm = L.mark_to_market(s["legs"], marks, p.multiplier)
        if mtm is not None:
            net = mtm + float(s.get("extra_pnl") or 0) - float(s.get("fees") or 0)
            # The day's limit for the flies that actually filled (stricter than the sized).
            limit = self._daily_loss_limit(
                {"contracts": min(int(l.get("qty") or 0) for l in s["legs"])})
            if net <= -limit + L.EPS:
                return f"filled flies' P&L {net:.2f} at/past the daily-loss limit {limit:.0f}", None
        return None, None

    def _chase_broker_stops(self, s: dict) -> bool:
        p = self.p
        return bool(p.broker_stops and hasattr(self.ex, "place_stop")
                    and s.get("mode") == "alpaca_paper")

    async def _protect_filled(self, s: dict) -> str | None:
        """Entry chase (user: the flies that filled are complete iron flies): every filled
        short gets its stop level (1.5x its average entry) and an Alpaca stop-limit for its
        filled quantity at once, while the remainder keeps working. When more flies fill
        (or the average entry moves the stop) the stop is re-sized: cancel-confirm (any
        fill that raced the cancel is booked), then placed again for the new quantity at
        the new level. Returns why the chase must end (a broker stop filled), else None."""
        p = self.p
        shorts = [l for l in s["legs"] if l["action"] == "SELL" and int(l.get("qty") or 0) > 0]
        for leg in shorts:
            leg["stop_level"] = round(L.stop_level(float(leg["entry_price"]), p.stop_mult), 4)
        if not self._chase_broker_stops(s):
            await store.save(s)
            return None
        for leg in shorts:
            open_qty = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
            if open_qty <= 0:
                continue
            bs = leg.get("broker_stop") or {}
            if bs.get("status") == "unresolved":
                continue                      # looked up by the chase's read-back
            price, limit = self._broker_stop_prices(leg)
            since = None
            if self._broker_stop_working(leg):
                resting = int(bs.get("qty") or 0) - int(bs.get("recorded") or 0)
                if (resting == open_qty and abs(float(bs.get("stop_price") or 0) - price) < 1e-9
                        and abs(float(bs.get("limit_price") or 0) - limit) < 1e-9):
                    continue
                since = self.clock.now()
                if not await self._retire_broker_stop(s, leg):
                    return "a broker stop could not be re-sized"
                if int(leg.get("exit_qty") or 0) > 0:
                    return f"the broker stop for {leg['role']} filled during the chase"
            await self._place_broker_stop(s, leg)
            if s["status"] == "error":
                return "halted"
            if since is not None:
                gap = (self.clock.now() - since).total_seconds()
                await self._log(f"broker stop for {leg['role']} re-sized to x{open_qty} "
                                f"(STOP {price:.2f}) after more flies filled; {gap:.1f}s with no "
                                "broker stop resting", category="trade",
                                data={"role": leg["role"], "qty": open_qty,
                                      "seconds_unprotected": round(gap, 2)})
        await store.save(s)
        return None

    async def _chase_stop_sync(self, s: dict) -> str | None:
        """During the entry chase, read the filled shorts' broker stops back (and look an
        unresolved placement up by its client id). A stop that filled ends the chase;
        otherwise any stop whose size or price no longer matches is re-sized."""
        for leg in s["legs"]:
            if leg["action"] != "SELL" or int(leg.get("qty") or 0) <= 0:
                continue
            st = (leg.get("broker_stop") or {}).get("status")
            if st == "working":
                await self._sync_broker_stop(s, leg)
            elif st == "unresolved":
                await self._resolve_broker_stop(s, leg)
            if s["status"] == "error":
                return "halted"
            if int(leg.get("exit_qty") or 0) > 0:
                return f"the broker stop for {leg['role']} filled during the chase"
        return await self._protect_filled(s)

    async def _log_entry_try(self, s: dict, w: dict, mid_c: float, nat_c: float,
                             min_credit: float | None) -> None:
        """One journal line per entry order sent (not per 1 s refresh): the limit, the
        live mid and natural credit (entry_min_credit when set), and each leg's top of
        book with its sizes (log only; ADR-0010 depth measurement). A try is never sent
        while the book is held for a stub (``_enter_combo`` logs the hold itself)."""
        legs = []
        for l in s["legs"]:
            q = self.feed.quote(l["symbol"])
            legs.append({"role": l["role"], "bid": getattr(q, "bid", None),
                         "ask": getattr(q, "ask", None),
                         "bid_size": getattr(q, "bid_size", None),
                         "ask_size": getattr(q, "ask_size", None)})
        sizes = ", ".join(f"{x['role']} {x['bid']}x{x['bid_size']}/{x['ask']}x{x['ask_size']}"
                          for x in legs)
        mc = "" if min_credit is None else f", min credit {min_credit:.2f}"
        await self._log(f"entry try x{w['qty']} body {float(s['body_strike']):g} at "
                        f"{w['limit']:.2f} (natural "
                        f"{nat_c:.2f}, mid {mid_c:.2f}{mc}; order {w['oid']}): {sizes}",
                        category="trade",
                        data={"limit": w["limit"], "natural": round(nat_c, 4),
                              "mid": round(mid_c, 4), "stub_held": False,
                              "body": float(s["body_strike"]),
                              "min_credit": (None if min_credit is None
                                             else round(min_credit, 4)),
                              "basis": self.p.entry_price_basis, "order_id": w["oid"],
                              "legs": legs})

    async def _subscribe_band(self, s: dict) -> None:
        """While the entry is unfilled: keep the strikes around the LIVE spot streaming
        (body +-prime_strike_band and the wings +-band), so a re-center usually lands on
        strikes that already have quotes."""
        spot = self.feed.spot(self.p.ticker)
        contracts = self._contracts.get(s["session_date"]) or []
        if spot is None or not contracts:
            return
        body, _w, _l = self._fly_at(contracts, spot.price)
        if body is not None:
            await self.feed.subscribe(self._band_symbols(contracts, body))

    async def _recenter(self, s: dict, body: float, wings: tuple, legs: list[dict],
                        spot: float, natural_before: float | None,
                        held_for: float = 0.0) -> dict:
        """Move the unfilled entry to the strike nearest the live spot (ADR-0019). Nothing
        has filled and no order rests: the new legs replace the old ones and are saved
        BEFORE any order is sent on them (ADR-0010 condition 6), so a restart cancels and
        reconciles the order actually resting. The next pass prices them only once they
        pass the same freshness, max_leg_spread and stub checks."""
        old = float(s["body_strike"])
        old_spot = s.get("spot_at_entry")
        old_legs = {l["role"]: l["strike"] for l in s["legs"]}
        s["legs"] = [dict(l, qty=0, exit_qty=0, status="pending") for l in legs]
        s["body_strike"], s["spot_at_entry"] = body, spot
        entry = {"time": _iso(self.clock.now()), "old_body": old, "new_body": body,
                 "spot": round(spot, 4), "old_spot": old_spot,
                 "held_seconds": round(held_for, 1),
                 "old_wings": [old_legs.get("long_call"),
                                                       old_legs.get("long_put")],
                 "new_wings": list(wings),
                 "natural_before": None if natural_before is None else round(natural_before, 4),
                 "natural_after": None}
        rec = dict(s.get("reconciliation") or {})
        rec["recenters"] = list(rec.get("recenters") or []) + [entry]
        s["reconciliation"] = rec
        await store.save(s)
        await self.feed.subscribe([l["symbol"] for l in legs])
        n = len(rec["recenters"])
        await self._log(
            f"entry re-centered: body {old:g} -> {body:g} (spot {spot:.2f}, "
            f"{abs(spot - old):.2f} from the body for {held_for:.0f}s); "
            f"wings {wings[0]:g}C/{wings[1]:g}P; natural before "
            + ("n/a" if natural_before is None else f"{natural_before:.2f}")
            + f"; re-center {n} today", category="decision", data=entry)
        if n == 6:
            await self._alert(f"{self._alert_prefix}_recenter_chop",
                              f"{self.p.ticker} fly: entry re-centered {n} times today "
                              "(a choppy market); still unfilled")
        return rec["recenters"][-1]

    def _cutoff_for(self, d: date, close: datetime) -> datetime:
        """The entry cutoff (ADR-0018): min(entry_fill_cutoff 15:00, close -
        entry_fill_cutoff_before_close), i.e. 15:00 on a normal day and 12:30 on a 13:00
        half day."""
        return min(datetime.combine(d, self.p.entry_fill_cutoff, tzinfo=ET),
                   close.astimezone(ET)
                   - timedelta(minutes=self.p.entry_fill_cutoff_before_close))

    def _entry_cutoff(self, s: dict) -> datetime:
        return self._cutoff_for(s["session_date"], s["close_time"])

    async def _enter_combo(self, s: dict, plan: dict) -> None:
        """Entry (user 2026-12-15, "No floor at all"): every try of the 4-leg combo is
        priced at the FRESH natural credit (short bids - long asks), with no floor
        (entry_min_credit, unset by default, can only raise it). A book whose natural is
        more than entry_max_natural_gap below its mid (a stub or gap) is never priced:
        the resting order keeps resting and the book is read again next second; it never
        skips the day. entry_price_basis "mid" keeps the 12-08 rule (exact fresh
        mid rounded up; optional concession ladder, off by default). Every
        entry_window_seconds the quotes (with the signal's per-leg guards) and the
        order are read again; the order is cancelled, confirmed terminal and resent for the
        remainder only when the fresh limit differs by >= 1 cent. Runs until every sized
        fly fills, entry_fill_cutoff (15:00 ET), the close, or a pause: no skipped day for
        price, same quantity as sized. A 429 backs off and keeps going; an ambiguous POST
        is resolved by its client id before anything else is sent; an unknown order state
        halts (the halt sweeps the day's legs). Never more flies than sized."""
        from app.broker.alpaca_client import occ_unpadded as ac_occ
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, occ as occ_of, status_of
        p = self.p
        target, filled, refreshes = plan["qty"], 0, 0
        signal_mid = float(plan["mid_credit"])
        # No floor (user 2026-12-15): the fill credit may be below the signal's natural, so
        # the max loss per fly can exceed what the sizing assumed (accepted by the user).
        # entry_min_credit, unset by default, is an optional raise-only minimum.
        min_credit = None if p.entry_min_credit is None else float(p.entry_min_credit)
        stub_held = False                     # live book held for a stub (logged once)
        # Re-centering (user 2026-12-15, ADR-0019): while nothing has filled.
        rc_since: datetime | None = None      # spot first seen far from the body
        last_rc: datetime | None = None       # the last re-center (cooldown)
        rc_pending: dict | None = None        # its audit entry, awaiting natural_after
        last_band_sub: datetime | None = None
        last_nat: float | None = None
        # The 15 s walk (user 2026-12-15, ADR-0021): the first order of a fly starts
        # entry_walk_fraction of the live gap above the live natural and walks down to
        # the natural over entry_walk_seconds; from then on, today's natural rule.
        walk_on = (p.entry_price_basis == "natural" and p.entry_walk_fraction > 0
                   and p.entry_walk_seconds > 0)
        walk_start: datetime | None = None    # the first order on the current fly
        walk_fills: list[dict] = []           # per fill: by a walked order?, vs its natural
        walk_sent = 0                         # orders transmitted above the natural
        started = self.clock.now()
        cutoff = self._entry_cutoff(s)
        self._entry_stats = {"refreshes": 0, "resends": 0, "rate_limited": 0,
                             "seconds": None, "limits": [], "recenters": 0}
        stats = self._entry_stats
        drifted, stopping = False, False
        guard_stale: datetime | None = None   # the filled legs' quotes went stale at
        protected = ""                        # why the chase ended early to protect fills
        last_stop_sync: datetime | None = None
        working: dict | None = None          # {"oid", "limit", "qty", "mids"}

        async def rest_read(oid: str):
            """One refresh of a resting order: wait the window, then ONE read (about
            one order GET a second while resting; Alpaca's ~200/min is shared)."""
            await self.clock.sleep(p.entry_window_seconds)
            return await self.ex.wait(oid, 0.0)

        async def book(o, w, *, final: bool) -> bool:
            """Book every fill this order has made since the last read (a resting order
            can fill in pieces; each piece is saved as soon as a read shows it, so a
            restart always finds Alpaca and the session in agreement). ``final``: the
            order must be terminal now (after a finish); otherwise it's unknown -> halt."""
            nonlocal filled, protected
            from app.strategies.iron_fly.alpaca_executor import _f, filled_qty
            if o is None or (final and status_of(o) not in TERMINAL):
                if final:
                    res = self.ex.combo_result(o, s["legs"], w["qty"], w["mids"], w["oid"],
                                               w["limit"])
                    await self._fatal(s, f"entry order state unknown: {res.detail}")
                    return False
                return True
            n = filled_qty(o)
            new = n - w["booked"]
            if new <= 0:
                if n == 0 and status_of(o) in TERMINAL and not (stopping and self._last_miss):
                    self._last_miss = f"combo {w['oid']} {status_of(o)} unfilled"
                return True
            by_sym = {ac_occ(x.get("symbol") or ""): x for x in o.get("legs") or []}
            prices = {}
            for l in s["legs"]:
                avg = _f((by_sym.get(occ_of(l)) or {}).get("filled_avg_price"))
                if avg is None:
                    await self._fatal(s, f"combo {w['oid']} filled {n} but {l['role']} has no "
                                         "fill price; reconcile")
                    return False
                total = abs(avg) * n
                prices[l["role"]] = (total - w["notional"].get(l["role"], 0.0)) / new
                w["notional"][l["role"]] = total
            w["booked"] = n
            for l in s["legs"]:
                self._add_entry(l, new, prices[l["role"]], w["mids"].get(l["role"]))
                self._record_fill(s, l, l["action"], new, prices[l["role"]],
                                  w["mids"].get(l["role"]), "entry", order_id=w["oid"])
            filled += new
            await store.save(s)
            if n > w["qty"] or filled > target:
                # Each order asks only for the remainder and the next waits for the previous
                # to be terminal, so this is Alpaca reporting more than asked: halt.
                await self._fatal(s, f"combo {w['oid']} filled {n} on an order for "
                                     f"{w['qty']}: over the sized {target} flies")
                return False
            # The flies that filled are complete positions: stops on them now.
            why = await self._protect_filled(s)
            if s["status"] == "error":
                return False
            if why and not protected:
                protected = why
            credit = L.net_credit(prices)
            if walk_on:
                # Classified by the ORDER that filled: was it sent above the natural (a
                # walked price)? Compared with the natural at that order's send.
                nat_w = w.get("natural_at_send")
                walk_fills.append({"qty": new, "in_walk": bool(w.get("walked")),
                                   "credit": credit, "limit": w["limit"],
                                   "natural": nat_w,
                                   "vs_natural": (None if nat_w is None
                                                  else round(credit - nat_w, 4))})
            elapsed = (self.clock.now() - started).total_seconds()
            stats["seconds"] = round(elapsed, 3)
            await self._log(f"combo fill {new} ({filled}/{target}) at credit {credit:.2f} "
                            f"(limit {w['limit']:.2f}; {elapsed:.1f}s and {refreshes} refreshes "
                            f"after the signal; order {w['oid']})", category="trade",
                            data={"limit": w["limit"], "credit": credit, "refreshes": refreshes,
                                  "resends": stats["resends"], "seconds": round(elapsed, 3),
                                  "prices": prices})
            return True

        while filled < target and (p.entry_max_tries is None or refreshes < p.entry_max_tries):
            now = self.clock.now()
            if await self._entries_paused() or now >= cutoff:
                if now >= cutoff:
                    prev = self._last_miss
                    self._last_miss = (f"not filled by the {cutoff:%H:%M} ET "
                                       f"entry cutoff ({refreshes} refreshes, "
                                       f"{stats['resends']} orders)"
                                       + (f"; last: {prev}" if prev else ""))
                break
            if filled and not protected and self._chase_broker_stops(s) and (
                    last_stop_sync is None or (now - last_stop_sync).total_seconds()
                    >= p.broker_stop_poll_seconds - L.EPS):
                last_stop_sync = now
                protected = await self._chase_stop_sync(s) or ""
                if s["status"] == "error":
                    return
            if filled and not protected:
                protected, guard_stale = self._chase_guard(s, guard_stale)
                protected = protected or ""
            if protected:
                self._last_miss = f"chase ended to protect the filled flies: {protected}"
                await self._log(f"entry chase ended at {filled}/{target}: {protected}; the "
                                "filled flies are managed now", level="warning")
                break
            if filled == 0 and p.recenter_distance > 0:
                if last_band_sub is None or (now - last_band_sub).total_seconds() >= 15.0:
                    last_band_sub = now
                    await self._subscribe_band(s)
                spot = self.feed.spot(p.ticker)
                sage = spot.age(now) if spot is not None else None
                far = (sage is not None and 0 <= sage <= p.max_quote_age
                       and abs(spot.price - float(s["body_strike"]))
                       >= p.recenter_distance - L.EPS)
                rc_since = (rc_since or now) if far else None
                if (far and (now - rc_since).total_seconds() >= p.recenter_confirm_seconds - L.EPS
                        and (last_rc is None or (now - last_rc).total_seconds()
                             >= p.recenter_cooldown_seconds - L.EPS)):
                    contracts = self._contracts.get(s["session_date"]) or []
                    body, wings, legs = self._fly_at(contracts, spot.price)
                    if legs is not None and abs(body - float(s["body_strike"])) > L.EPS:
                        if working:           # cancel-confirm, booking any racing fill
                            w, working = working, None
                            if not await book(await self.ex.finish(w["oid"]), w, final=True):
                                return
                        held_for = (now - rc_since).total_seconds() if rc_since else 0.0
                        rc_since = None
                        if filled:
                            await self._log(
                                f"re-center to {body:g} abandoned: {filled} filled while the "
                                f"order was cancelled; the rest stays on {s['body_strike']:g}",
                                category="decision")
                            continue
                        last_rc = now
                        rc_pending = await self._recenter(s, body, wings, legs, spot.price,
                                                          last_nat, held_for)
                        stats["recenters"] += 1
                        walk_start = None     # a new fly: its walk starts afresh
                        stub_held = False
                        continue
            quotes, why = self._fresh_quotes(s["legs"], max_age=p.max_quote_age,
                                             max_spread=p.max_leg_spread)
            if quotes is None:
                # No guarded quote: never re-price; a resting order keeps resting.
                self._last_miss = why
                if working:
                    o = await rest_read(working["oid"])
                    if not await book(o, working, final=False):
                        return
                    if o is not None and status_of(o) in TERMINAL:
                        working = None
                else:
                    await self.clock.sleep(p.entry_quote_wait_seconds)
                continue
            mid_c, nat_c = L.combo_credits(quotes)
            cw, pw = L.wing_widths(float(s["body_strike"]),
                                   self._leg(s, "long_call")["strike"],
                                   self._leg(s, "long_put")["strike"])
            if mid_c <= 0 or mid_c >= max(cw, pw):
                # The signal's plausibility check, on every try (re-centered legs
                # included): a garbage book is never priced; a resting order keeps resting.
                self._last_miss = (f"implausible mid credit {mid_c:.2f} for {cw:g}/{pw:g} "
                                   "wings")
                if working:
                    o = await rest_read(working["oid"])
                    if not await book(o, working, final=False):
                        return
                    if o is not None and status_of(o) in TERMINAL:
                        working = None
                else:
                    await self.clock.sleep(p.entry_window_seconds)
                continue
            last_nat = nat_c
            if rc_pending is not None:        # the first clean book after a re-center
                rc_pending["natural_after"] = round(nat_c, 4)
                rc_pending["mid_after"] = round(mid_c, 4)
                rc_pending = None
                # Slippage and any drift check measure against the new fly, not the old.
                signal_mid = mid_c
                plan["mid_credit"], plan["natural_credit"] = mid_c, nat_c
                s["mid_credit"] = mid_c
                await store.save(s)
            if p.entry_max_drift is not None and mid_c < signal_mid - p.entry_max_drift - L.EPS:
                self._last_miss = (f"credit moved away: mid {mid_c:.2f} vs {signal_mid:.2f} "
                                   f"at the signal (> {p.entry_max_drift:.2f})")
                drifted = True
                break
            if p.entry_price_basis == "natural":
                # User 2026-12-15: the fresh natural credit, no floor. The signal's stub
                # guard, extended to every try: a natural more than entry_max_natural_gap
                # below the mid is a stub or a gap, never a price to sell at.
                gap = mid_c - nat_c
                stub = gap > p.entry_max_natural_gap + L.EPS
                if stub != stub_held:
                    stub_held = stub
                    if not stub:
                        self._last_miss = ""  # an earlier hold isn't the day's last miss
                    await self._log(
                        (f"entry held for a stub: live natural {nat_c:.2f} is {gap:.2f} "
                         f"below the mid {mid_c:.2f} (more than "
                         f"{p.entry_max_natural_gap:.2f}); not priced there, re-reading "
                         "every second")
                        if stub else
                        (f"entry stub cleared: live natural {nat_c:.2f} is {gap:.2f} below "
                         f"the mid {mid_c:.2f}; pricing at the natural again"),
                        category="decision",
                        data={"natural": round(nat_c, 4), "mid": round(mid_c, 4),
                              "gap": round(gap, 4), "stub_held": stub})
                if stub:
                    self._last_miss = (f"entry held for a stub: natural {nat_c:.2f} is "
                                       f"{gap:.2f} below the mid {mid_c:.2f}")
                    if working:               # the resting order keeps resting
                        o = await rest_read(working["oid"])
                        if not await book(o, working, final=False):
                            return
                        if o is not None and status_of(o) in TERMINAL:
                            working = None
                    else:
                        await self.clock.sleep(p.entry_window_seconds)
                    continue
                limit = L.round_to_tick(nat_c, p.tick, "down")
                if walk_on:
                    t = 0.0 if walk_start is None else (now - walk_start).total_seconds()
                    left = max(0.0, 1.0 - t / p.entry_walk_seconds)
                    limit = round(limit + L.round_to_tick(
                        p.entry_walk_fraction * gap * left, p.tick, "down"), 10)
                if min_credit is not None:
                    limit = max(limit, L.round_to_tick(min_credit, p.tick, "up"))
            else:
                concession = L.entry_concession(refreshes, mid_tries=p.entry_mid_tries,
                                                step=p.entry_reprice_step,
                                                cap=p.max_entry_concession)
                limit = L.round_to_tick(mid_c - concession, p.tick, "up")
            refreshes += 1
            stats["refreshes"] = refreshes
            if working and abs(limit - working["limit"]) < p.tick - L.EPS:
                o = await rest_read(working["oid"])   # keep resting
            else:
                if working:
                    w, working = working, None
                    if not await book(await self.ex.finish(w["oid"]), w, final=True):
                        return
                    if filled >= target or protected:
                        continue              # the loop top ends it (filled / protected)
                qty = target - filled
                mids = {l["role"]: L.mid(*quotes[l["role"]]) for l in s["legs"]}
                res = await self.ex.place(self.ex.combo_body(s["legs"], qty, limit),
                                          "fly_open", qty)
                if res.status == "rate_limited":
                    stats["rate_limited"] += 1
                    self._last_miss = res.detail
                    await self.clock.sleep(p.rate_limit_backoff_seconds)
                    continue
                if res.status == "not_placed":
                    self._last_miss = res.detail
                    await self._log(f"entry order not placed ({res.detail}); sending again",
                                    level="warning")
                    continue
                if res.status == "rejected":
                    s["reason"] = f"combo rejected: {res.detail}"
                    break
                if res.status == "unknown":
                    await self._fatal(s, f"entry order state unknown: {res.detail}")
                    return
                nat_floor = L.round_to_tick(nat_c, p.tick, "down")
                walked = walk_on and limit > nat_floor + L.EPS
                working = {"oid": res.order_id, "limit": limit, "qty": qty, "mids": mids,
                           "booked": 0, "notional": {}, "walked": walked,
                           "natural_at_send": nat_floor}
                walk_sent += int(walked)
                if walk_start is None:
                    walk_start = self.clock.now()   # the walk clock: the first order sent
                stats["resends"] += 1
                stats["limits"].append(round(limit, 2))
                await self._log_entry_try(s, working, mid_c, nat_c, min_credit)
                o = await rest_read(working["oid"])
            if not await book(o, working, final=False):
                return
            if o is not None and status_of(o) in TERMINAL:
                working = None
        if working:                           # stopping: cancel-confirm the resting order
            w, working = working, None
            stopping = True                   # keep the cutoff / drift reason already set
            if not await book(await self.ex.finish(w["oid"]), w, final=True):
                return
        await self.ex.cancel_all()
        if not filled and refreshes and not drifted and not self._last_miss:
            self._last_miss = f"{refreshes} refreshes, not filled at the mid"
        if walk_on and (walk_sent or walk_fills):
            # One line per entry: did the walk send an above-natural price, did a walked
            # order fill, and by how much vs the natural at that order's send.
            q = sum(f["qty"] for f in walk_fills)
            in_q = sum(f["qty"] for f in walk_fills if f["in_walk"])
            vs = [f["vs_natural"] * f["qty"] for f in walk_fills if f["vs_natural"] is not None]
            avg = round(sum(vs) / q, 4) if vs and q else None
            stats["walk"] = {"attempted": walk_sent > 0, "walked_orders": walk_sent,
                             "filled_in_walk": in_q > 0, "qty_in_walk": in_q, "qty": q,
                             "vs_natural": avg, "fills": walk_fills}
            await self._log(
                f"entry walk: {'attempted' if walk_sent else 'not attempted (no gap)'} "
                f"({walk_sent} above-natural orders); filled during the walk: "
                f"{'yes' if in_q else 'no'} ({in_q}/{q}); improvement vs the natural at "
                f"send: {'n/a' if avg is None else f'{avg:+.2f}'} per fly",
                category="trade", data=stats["walk"])
        if 0 < filled < target:
            await self._log(f"combo partially filled {filled}/{target}; remainder cancelled, "
                            f"trading {filled}", level="warning")

    async def _fill_single(self, s: dict, leg: dict, side: str, qty: int,
                           attempts: int) -> int:
        """Marketable-limit entry for one leg, repriced from the live touch each try."""
        if s["status"] == "error":
            return 0
        got = 0
        for _ in range(max(1, attempts)):
            if await self._entries_paused() or self.clock.now() >= s["close_time"]:
                break
            q = self.feed.quote(leg["symbol"])
            if q is not None and L.quote_valid(q.bid, q.ask):
                lim = L.marketable_limit(side, q.bid, q.ask, self.p.limit_through, self.p.tick)
                if lim is not None:
                    res = await self.ex.single(leg, side, qty - got, lim,
                                               max_age=self.p.max_quote_age)
                    if res.status == "unknown":
                        await self._fatal(s, f"leg-in order state unknown: {res.detail}")
                        break
                    if not res.filled_qty:
                        self._last_miss = res.detail
                    if res.filled_qty:
                        px, m = res.prices[leg["role"]], res.mids.get(leg["role"])
                        self._add_entry(leg, res.filled_qty, px, m)
                        self._record_fill(s, leg, side, res.filled_qty, px, m, "entry",
                                          order_id=res.order_id)
                        got += res.filled_qty
                        await store.save(s)     # a restart must see every fill
            if got >= qty:
                break
            await self.clock.sleep(self.p.entry_reprice_seconds)
        await self.ex.cancel_all()
        return got

    async def _unwind(self, s: dict, leg: dict, qty: int) -> None:
        """Close ``qty`` of an entry leg that has no matching partner. Moves the qty out
        of the leg into extra_pnl so only balanced flies remain."""
        if qty <= 0 or s["status"] == "error":
            return
        entry = leg["entry_price"]
        tmp = dict(leg, qty=qty, exit_qty=0, exit_price=None)
        until = self.clock.now() + timedelta(seconds=60)
        got, px, no_bid = await self._close_qty(s, tmp, qty, "unwind", until)
        if got:
            s["extra_pnl"] = round(float(s["extra_pnl"]) + L.leg_gross_pnl(
                leg["action"], entry, px, got, self.p.multiplier), 2)
        leg["qty"] = int(leg["qty"]) - got
        short = qty - got
        if short and leg["action"] == "BUY" and no_bid:
            # A cash-settled long wing nobody bids for: worthless, harmless (defined
            # risk); book it at 0.
            leg["qty"] -= short
            s["extra_pnl"] = round(float(s["extra_pnl"]) + L.leg_gross_pnl(
                "BUY", entry, 0.0, short, self.p.multiplier), 2)
            self._record_fill(s, tmp, "SELL", short, 0.0, None, "abandon", fee=False)
        elif short and s["status"] != "error":
            await self._fatal(s, f"could not unwind {short}x {leg['role']} {leg['symbol']}")
        await store.save(s)

    async def _complete_leg(self, s: dict, leg: dict, side: str, want: int) -> None:
        """Bring an entry leg up to ``want`` (user 2026-12-08: "try to fill all legs at mid
        price for another 5 times than market order"): completion_mid_tries at the fresh
        mid (1 s each, cancel-confirmed), then a marketable limit at the takeable price for
        up to completion_marketable_seconds. In-process only; never more than ``want``."""
        from app.strategies.iron_fly.alpaca_executor import option_tick
        p = self.p
        tries = 0
        deadline = None
        # One overall bound: the mid tries plus the marketable phase (a leg with no usable
        # quote must never keep the entry waiting until the close).
        give_up = self.clock.now() + timedelta(
            seconds=p.completion_mid_tries * (p.entry_window_seconds + 2.0)
            + p.completion_marketable_seconds)
        while int(leg.get("qty") or 0) < want and s["status"] != "error":
            if (await self._entries_paused() or self.clock.now() >= s["close_time"]
                    or self.clock.now() >= give_up):
                return
            need = want - int(leg.get("qty") or 0)
            q, why = self._fresh_quotes([leg], max_age=p.max_quote_age)
            if q is None:
                if deadline is not None and self.clock.now() >= deadline:
                    return
                await self.clock.sleep(p.entry_quote_wait_seconds)
                continue
            bid, ask = q[leg["role"]]
            if tries < p.completion_mid_tries:
                m = L.mid(bid, ask)
                tick = option_tick(m, self.p.ticker)
                lim, window = L.round_to_tick(m, tick, "up" if side == "BUY" else "down"), \
                    p.entry_window_seconds
            else:
                if deadline is None:
                    deadline = self.clock.now() + timedelta(seconds=p.completion_marketable_seconds)
                if self.clock.now() >= deadline:
                    return
                lim = L.marketable_limit(side, bid, ask, p.limit_through, p.tick)
                window = None
                if lim is None:
                    await self.clock.sleep(p.entry_quote_wait_seconds)
                    continue
            tries += 1
            res = await self.ex.single(leg, side, need, lim, max_age=p.max_quote_age,
                                       window=window)
            if res.status == "unknown":
                await self._fatal(s, f"completion order state unknown: {res.detail}", leg=leg)
                return
            if not res.filled_qty:
                await self.clock.sleep(p.entry_quote_wait_seconds)   # time always moves on
            if res.filled_qty:
                n = min(res.filled_qty, need)
                px, mm = res.prices[leg["role"]], res.mids.get(leg["role"])
                self._add_entry(leg, res.filled_qty, px, mm)
                self._record_fill(s, leg, side, res.filled_qty, px, mm, "entry",
                                  order_id=res.order_id)
                await store.save(s)
                if res.filled_qty > n:
                    await self._fatal(s, f"completion of {leg['role']} filled "
                                         f"{res.filled_qty} for {need}: over the sized qty",
                                      leg=leg)
                    return

    async def _enter_legged(self, s: dict, plan: dict) -> None:
        """Defensive leg-in: BOTH wings first, then the body, never more body than wings.
        A leg that comes up short is COMPLETED in-process (fresh mid x5, then marketable
        for up to 60 s); anything still unpaired is unwound (excess body before excess
        wings) and the strategy halts with an alert."""
        attempts = max(1, int(self.p.entry_legged_attempts))
        q = plan["qty"]
        lc, lp = self._leg(s, "long_call"), self._leg(s, "long_put")
        sc, sp = self._leg(s, "short_call"), self._leg(s, "short_put")
        await self._fill_single(s, lc, "BUY", q, attempts)
        await self._fill_single(s, lp, "BUY", q, attempts)
        if s["status"] == "error":
            return
        top = max(lc["qty"], lp["qty"])
        if top == 0:
            s["reason"] = "wings did not fill; no body sold"
            return
        for leg in (lc, lp):                     # complete a lagging wing
            await self._complete_leg(s, leg, "BUY", top)
        w = min(lc["qty"], lp["qty"])
        if s["status"] == "error":
            return
        await self._fill_single(s, sc, "SELL", w, attempts)
        await self._fill_single(s, sp, "SELL", w, attempts)
        for leg in (sc, sp):                     # complete the body to the wings
            await self._complete_leg(s, leg, "SELL", w)
        f = min(sc["qty"], sp["qty"], lc["qty"], lp["qty"])
        unpaired = any(int(l["qty"]) != f for l in (sc, sp, lc, lp))
        await self._unwind(s, sc, sc["qty"] - f)      # excess short body first
        await self._unwind(s, sp, sp["qty"] - f)
        await self._unwind(s, lc, lc["qty"] - f)      # then excess protection
        await self._unwind(s, lp, lp["qty"] - f)
        if unpaired and s["status"] != "error":
            await self._fatal(s, f"entry legs could not be completed to a paired fly "
                                 f"(trading {f}); excess unwound")
        await store.save(s)

    async def _fatal(self, s: dict, msg: str, *, leg: dict | None = None) -> None:
        """Halt this strategy. Working orders on the day's legs are cancelled, EXCEPT the
        recorded broker-side stops of legs the problem doesn't involve: when management
        stops, those stops are the shorts' only protection."""
        s["status"] = "error"
        s["reason"] = msg
        await store.save(s)
        await store.set_halt(msg, key=self.key)
        cleanup = ""
        if hasattr(self.ex, "cancel_working_for"):
            others = [l for l in s.get("legs") or []
                      if l is not leg and (leg is None or l.get("role") != leg.get("role"))]
            keep = {l["broker_stop"]["order_id"] for l in others if self._broker_stop_working(l)}
            # Another short whose broker stop is unresolved may have it resting (id
            # unknown): leave that symbol alone, it may be that short's only protection.
            spared = {id(l) for l in others
                      if (l.get("broker_stop") or {}).get("status") == "unresolved"}
            sweep = [l for l in s.get("legs") or [] if id(l) not in spared]
            # Best effort: an order behind an "unknown" result has no id, so cancel by
            # symbol whatever app order still works on the day's legs.
            try:
                n, problem = await self.ex.cancel_working_for(sweep, keep=keep)
                cleanup = (f"; working orders on the legs: cancelled {n}"
                           + (f", PROBLEM: {problem}" if problem else "")
                           + (f"; {len(keep)} broker stop(s) left resting" if keep else "")
                           + (f"; {len(spared)} unresolved broker stop(s) left in place"
                              if spared else ""))
            except Exception as exc:  # noqa: BLE001 - never mask the original error
                cleanup = f"; cancel of working orders failed: {exc!r}"
        await self._log(f"{self.p.ticker} fly halted: {msg}{cleanup}", level="error")
        await self._alert(f"{self._alert_prefix}_error", f"{self.p.ticker} fly: {msg}{cleanup}")

    # ------------------------------------------------------------------ exits
    async def _close_qty(self, s: dict, leg: dict, qty: int, kind: str,
                         until: datetime) -> tuple[int, float, bool]:
        """Marketable-limit close of ``qty`` (BUY back a short / SELL a long), repriced
        from the live touch until filled or ``until`` (``until=now`` = one attempt).
        A quote older than feed_stale_alert_seconds does not fill. Returns (filled,
        avg, no_bid)."""
        side = "BUY" if leg["action"] == "SELL" else "SELL"
        got, notional, no_bid = 0, 0.0, False
        while got < qty:
            if self.clock.now() >= s["close_time"]:
                break
            q = self.feed.quote(leg["symbol"])
            market = False
            if q is not None and L.quote_valid(q.bid, q.ask):
                if kind == "stop" and q.bid > 0:
                    # capped near the mid, stepping up per unfilled attempt: never pay a
                    # stub offer outright (2026-11-25: a 9.99 ask -> 10.05 limit)
                    lim = L.stop_close_limit(q.bid, q.ask, through=self.p.limit_through,
                                             tick=self.p.tick,
                                             attempt=int(leg.get("stop_attempts") or 0),
                                             cap_abs=self.p.stop_close_cap_abs,
                                             cap_pct=self.p.stop_close_cap_pct,
                                             max_spread_abs=self.p.stop_max_spread_abs,
                                             max_spread_pct=self.p.stop_max_spread_pct)
                    from app.strategies.iron_fly.alpaca_executor import option_tick
                    root_tick = option_tick(lim, self.p.ticker)
                    if root_tick > self.p.tick + 1e-9:
                        # XSP from $3.00 trades in nickels: price on the nickel here, with
                        # the cap rounded DOWN, so the executor's own nickel rounding (up,
                        # for a BUY) can't push the limit past the cap.
                        lim = L.stop_close_limit(
                            q.bid, q.ask, through=self.p.limit_through, tick=root_tick,
                            attempt=int(leg.get("stop_attempts") or 0),
                            cap_abs=self.p.stop_close_cap_abs,
                            cap_pct=self.p.stop_close_cap_pct,
                            max_spread_abs=self.p.stop_max_spread_abs,
                            max_spread_pct=self.p.stop_max_spread_pct, cap_rounding="down")
                else:
                    lim = L.marketable_limit(side, q.bid, q.ask, self.p.limit_through,
                                             self.p.tick)
                if lim is None:
                    no_bid = True
                    break
                if market:
                    res = await self.ex.single(leg, side, qty - got, lim, market=True,
                                               max_age=self.p.stop_max_quote_age)
                else:
                    res = await self.ex.single(leg, side, qty - got, lim,
                                               max_age=self.p.feed_stale_alert_seconds)
                if res.status == "unknown":     # a real order may have filled unseen
                    await self._fatal(s, f"{kind} close for {leg['role']} state unknown: "
                                         f"{res.detail}", leg=leg)
                    break
                if res.status == "rejected":
                    await self._log(f"{kind} close rejected for {leg['role']}: {res.detail}",
                                    level="error")
                    key = (s.get("session_date"), leg["role"], kind)
                    if key not in self._reject_alerted:     # an unclosed short: tell a human
                        self._reject_alerted.add(key)
                        await self._alert(f"{self._alert_prefix}_close_rejected",
                                          f"{self.p.ticker} {kind} close for {leg['role']} rejected: "
                                          f"{res.detail}")
                    break
                if res.filled_qty:
                    px, m = res.prices[leg["role"]], res.mids.get(leg["role"])
                    self._record_fill(s, leg, side, res.filled_qty, px, m, kind,
                                      order_id=res.order_id)
                    got += res.filled_qty
                    notional += px * res.filled_qty
                    continue
            if self.clock.now() >= until:
                break
            await self.clock.sleep(self.p.close_retry_seconds)
        await self.ex.cancel_all()
        return got, (notional / got if got else 0.0), no_bid

    def _sane_quote(self, q) -> bool:
        """Fresh, two-sided and not stub-wide: the only book a market stop close is sent
        into (the same spread test as the stop trigger)."""
        if q is None or not L.quote_valid(q.bid, q.ask) or q.bid <= 0:
            return False
        age = q.age(self.clock.now())
        if age is None or age > self.p.stop_max_quote_age:
            return False
        m = L.mid(q.bid, q.ask)
        return q.ask - q.bid <= max(self.p.stop_max_spread_abs,
                                    self.p.stop_max_spread_pct * m) + 1e-9

    def _moved_since_quote(self, symbol: str | None, spot_now) -> bool:
        """True when the underlying has moved more than feed_quiet_max_move since ``symbol``'s newest
        quote arrived (unknown -> False)."""
        seen = self._spot_at_quote.get(symbol) if symbol else None
        if seen is None or spot_now is None or not seen[1]:
            return False
        return abs(spot_now.price - seen[1]) / seen[1] > self.p.feed_quiet_max_move

    async def _watch_held_stop(self, s: dict, leg: dict, q, key: tuple,
                               underlying_moved: bool = False) -> None:
        """Alert ONCE per episode when the stop guard has held this short's stop back for
        >= stop_held_alert_seconds (stale / one-sided quote, or the mid or raw ask at or
        above the stop on a quote the guard won't act on). Re-arms when it clears.
        Alerting only: never changes a stop decision or an order."""
        p = self.p
        now = self.clock.now()
        if q is None:
            reason = "no quote"
        else:
            reason = L.stop_held_reason(
                q.bid, q.ask, q.age(now), leg["stop_level"], p.stop_trigger,
                max_age=p.stop_max_quote_age, max_spread_abs=p.stop_max_spread_abs,
                max_spread_pct=p.stop_max_spread_pct, near_fraction=p.stop_held_near_fraction,
                underlying_moved=underlying_moved)
        if reason is None:
            self._held_since.pop(key, None)
            self._held_alerted.discard(key)
            return
        since = self._held_since.setdefault(key, now)
        if key in self._held_alerted or (now - since).total_seconds() < p.stop_held_alert_seconds:
            return
        self._held_alerted.add(key)
        quote = "none" if q is None else f"{q.bid}/{q.ask} (age {q.age(now)}s)"
        msg = (f"stop for {leg['role']} {leg['symbol']} held back for "
               f"{(now - since).total_seconds():.0f}s: {reason}; quote {quote}, stop "
               f"{leg['stop_level']:.4f}. Check the leg; the guard is not acting on it.")
        await self._log(msg, level="warning")
        await self._alert(f"{self._alert_prefix}_stop_held", f"{self.p.ticker} fly: {msg}")

    async def _stop_leg(self, s: dict, leg: dict, trigger_quote=None) -> None:
        """Mark the leg 'stopping' (persisted first), then make ONE buy-to-close attempt.
        _manage calls this again every tick while the leg stays 'stopping', so a close
        that cannot fill never blinds the other short's stop or the daily-loss check.
        Whatever is still open at the close is flattened or goes to broker expiry.
        Before the close: the broker stop is retired, and Alpaca's actual position must
        show the short still open (``_short_position_ok``); a transient read failure
        leaves the leg "stopping" (retried next tick), never a blind close."""
        retired = await self._retire_broker_stop(s, leg)
        if s["status"] == "error" or leg["status"] not in ("open", "stopping"):
            return
        if int(leg.get("exit_qty") or 0) >= int(leg["qty"]):
            return                     # the broker stop filled it while being cancelled
        first = leg["status"] != "stopping"
        if first:
            held_key = (s.get("session_date"), leg["role"])     # stopped: held alert re-arms
            self._held_since.pop(held_key, None)
            self._held_alerted.discard(held_key)
            leg["status"] = "stopping"
            leg["stop_triggered_at"] = _iso(self.clock.now())
            if trigger_quote is not None:
                leg["stop_trigger_quote"] = [trigger_quote.bid, trigger_quote.ask]
            await store.save(s)        # persisted BEFORE the close order
            await self._log(
                f"STOP {leg['role']} {leg['symbol']}: buy-to-close "
                f"{(trigger_quote.ask if trigger_quote else float('nan')):.2f} >= stop "
                f"{leg['stop_level']:.4f} (entry {leg['entry_price']:.2f})", category="signal")
        if not retired:
            await store.save(s)        # couldn't check the leg yet: retried next tick
            return
        if not leg.get("position_checked"):
            if not await self._short_position_ok(s, leg):
                await store.save(s)    # unreadable (retry), booked an unseen fill, or halted
                return
            leg["position_checked"] = True       # nothing of ours rests on it any more
        remaining = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
        if self.p.stop_close_at_mid:
            got, px = await self._stop_close_mid(s, leg, remaining)
        else:
            got, px, _ = await self._close_qty(s, leg, remaining, "stop", self.clock.now())
        if got:
            self._add_exit(leg, got, px, by_order=True)
        if int(leg.get("exit_qty") or 0) < int(leg["qty"]):
            leg["stop_attempts"] = int(leg.get("stop_attempts") or 0) + 1   # step the cap up
        if int(leg.get("exit_qty") or 0) >= int(leg["qty"]):
            await self._finish_leg(s, leg, "stopped", "stop")
            px = float(leg["exit_price"])
            if self.p.stop_close_at_mid and leg.get("stop_triggered_at"):
                gap = (self.clock.now() - datetime.fromisoformat(leg["stop_triggered_at"])
                       ).total_seconds()
                await self._log(f"app stop close for {leg['role']} filled at the mid after "
                                f"{gap:.1f}s with no broker stop resting", category="trade",
                                data={"role": leg["role"], "seconds_unprotected": round(gap, 2)})
            await self._log(
                f"STOPPED {leg['role']} x{leg['qty']} @ {px:.2f} (stop "
                f"{leg['stop_level']:.4f}, slippage vs stop {px - leg['stop_level']:+.2f}); "
                f"leg P&L ${leg['pnl']:.2f}. Other legs unchanged.", category="trade",
                data={"role": leg["role"], "fill": px, "stop_level": leg["stop_level"],
                      "slippage_vs_stop": round(px - leg["stop_level"], 4),
                      "pnl": leg["pnl"]})
        elif first:
            await self._log(f"stop close for {leg['role']} not filled yet "
                            f"({leg.get('exit_qty') or 0}/{leg['qty']}); retrying every tick",
                            level="warning")
        await store.save(s)

    async def _stop_close_mid(self, s: dict, leg: dict, qty: int) -> tuple[int, float]:
        """One step of the app's stop close (user's FINAL rule, ADR-0011): a buy-to-close
        resting at the FRESH mid, rounded up to the cent (to the next nickel at/above
        $3.00), no price cap. Each call (every monitor tick) re-reads the quote and the
        order; the order is cancelled, confirmed terminal and resent for the remainder
        only when the fresh limit moved by >= one tick. A quote that fails the stop's
        guards never re-prices (a resting order keeps resting). One read per call: the
        monitor's 1 s cadence paces it, and the other legs are never held up behind it.
        A rejected close backs off 2, 4 ... 60 s and alerts once. Returns (filled, avg)."""
        from app.strategies.iron_fly.alpaca_executor import TERMINAL, option_tick, status_of
        p = self.p
        key = (s.get("session_date"), leg["role"])
        w = self._stop_close_orders.get(key)
        got, notional = 0, 0.0

        async def book(o, w, *, final: bool) -> bool:
            """Book the fills since the last read (saved at once: a restart finds Alpaca
            and the session in agreement). ``final``: after a finish, the order must be
            terminal, else its state is unknown -> halt."""
            nonlocal got, notional
            from app.strategies.iron_fly.alpaca_executor import _f, filled_qty
            if o is None or (final and status_of(o) not in TERMINAL):
                if final:
                    await self._fatal(s, f"stop close {w['oid']} for {leg['role']} state "
                                         "unknown after cancel; not sending another", leg=leg)
                    return False
                return True
            n = filled_qty(o)
            new = n - w["booked"]
            if new <= 0:
                return True
            avg = _f(o.get("filled_avg_price"))
            if avg is None:
                await self._fatal(s, f"stop close {w['oid']} filled {n} without a price", leg=leg)
                return False
            total = abs(avg) * n
            px = (total - w["notional"]) / new
            w["booked"], w["notional"] = n, total
            self._record_fill(s, leg, "BUY", new, px, w["mids"].get(leg["role"]), "stop",
                              order_id=w["oid"])
            got += new
            notional += px * new
            return True

        q = self.feed.quote(leg["symbol"])
        now = self.clock.now()
        sane = (q is not None and L.quote_valid(q.bid, q.ask) and q.bid > 0
                and (q.age(now) is not None and q.age(now) <= p.stop_max_quote_age)
                and q.ask - q.bid <= max(p.stop_max_spread_abs,
                                         p.stop_max_spread_pct * L.mid(q.bid, q.ask)) + L.EPS)
        if not sane:
            o = await self.ex.wait(w["oid"], 0.0) if w else None
        else:
            m = L.mid(q.bid, q.ask)
            limit = L.round_to_tick(m, option_tick(m, p.ticker), "up")
            if w and abs(limit - w["limit"]) < option_tick(limit, p.ticker) - L.EPS:
                o = await self.ex.wait(w["oid"], 0.0)
            else:
                if w:
                    self._stop_close_orders.pop(key, None)
                    if not await book(await self.ex.finish(w["oid"]), w, final=True):
                        return got, (notional / got if got else 0.0)
                    w = None
                    qty -= got
                if qty <= 0:
                    return got, (notional / got if got else 0.0)
                rejects, retry_at = self._stop_close_rejects.get(key, (0, None))
                if retry_at is not None and now < retry_at:
                    return got, (notional / got if got else 0.0)     # backing off a reject
                body, intent = self.ex.single_body(leg, "BUY", qty, limit)
                res = await self.ex.place(body, f"leg_{intent}", qty)
                if res.status in ("rate_limited", "not_placed"):
                    return got, (notional / got if got else 0.0)     # next tick tries again
                if res.status == "rejected":
                    # A persistent reject must not become one POST a second: back off
                    # 2, 4, 8 ... 60 s and alert on the first one (the short is unprotected).
                    rejects += 1
                    wait_s = min(2.0 ** rejects, 60.0)
                    self._stop_close_rejects[key] = (rejects, now + timedelta(seconds=wait_s))
                    msg = (f"stop close at the mid rejected for {leg['role']} ({rejects}x): "
                           f"{res.detail}; retrying in {wait_s:.0f}s")
                    await self._log(msg, level="error")
                    if rejects == 1:
                        await self._alert(f"{self._alert_prefix}_stop_close",
                                          f"{self.p.ticker} fly: {msg}")
                    return got, (notional / got if got else 0.0)
                self._stop_close_rejects.pop(key, None)
                if res.status == "unknown":
                    await self._fatal(s, f"stop close for {leg['role']} state unknown: "
                                         f"{res.detail}", leg=leg)
                    return got, 0.0
                w = {"oid": res.order_id, "limit": limit, "qty": qty,
                     "mids": {leg["role"]: m}, "booked": 0, "notional": 0.0}
                self._stop_close_orders[key] = w
                o = await self.ex.wait(w["oid"], 0.0)
        if w:
            if not await book(o, w, final=False):
                return got, 0.0
            if o is not None and status_of(o) in TERMINAL:
                self._stop_close_orders.pop(key, None)
        return got, (notional / got if got else 0.0)

    async def _finish_stop_closes(self, s: dict) -> None:
        """Cancel-confirm and book any resting mid-priced stop close (before a flatten or
        any other close of the leg, and at the end of monitoring): never two closes."""
        for leg in list(s.get("legs") or []):
            key = (s.get("session_date"), leg["role"])
            w = self._stop_close_orders.pop(key, None)
            if not w:
                continue
            from app.strategies.iron_fly.alpaca_executor import TERMINAL, _f, filled_qty, status_of
            o = await self.ex.finish(w["oid"])
            if o is None or status_of(o) not in TERMINAL:
                await self._fatal(s, f"stop close {w['oid']} for {leg['role']} state unknown "
                                     "after cancel", leg=leg)
                return
            n = filled_qty(o)
            new = n - w.get("booked", 0)
            avg = _f(o.get("filled_avg_price"))
            if new > 0 and avg is None:
                await self._fatal(s, f"stop close {w['oid']} for {leg['role']} filled {n} "
                                     "without a price; reconcile", leg=leg)
                return
            if new > 0:
                total = abs(avg) * n
                px = (total - w.get("notional", 0.0)) / new
                self._record_fill(s, leg, "BUY", new, px, w["mids"].get(leg["role"]), "stop",
                                  order_id=w["oid"])
                self._add_exit(leg, new, px, by_order=True)
                if int(leg.get("exit_qty") or 0) >= int(leg["qty"]):
                    await self._finish_leg(s, leg, "stopped", "stop")
            await store.save(s)

    async def _flatten(self, s: dict, reason: str) -> None:
        """Close every open leg, shorts first, one attempt per leg per round until all
        are closed or the session close, so a leg with no usable quote never holds up
        the others. A leg nobody bids for is left to broker expiry."""
        await self._finish_stop_closes(s)     # never two closes on one leg
        if s["status"] == "error":
            return
        left = sorted(self._legs_open(s), key=lambda l: l["action"] != "SELL")
        while left and self.clock.now() < s["close_time"]:
            for leg in list(left):
                if leg["action"] == "BUY" and any(
                        l["action"] == "SELL" and l["right"] == leg["right"] for l in left):
                    # Leave the matching protective wing in place until the short
                    # is fully bought to close, including across retries.
                    continue
                if leg["action"] == "SELL":
                    retired = await self._retire_broker_stop(s, leg)
                    if s["status"] == "error":
                        await store.save(s)
                        return
                    if leg["status"] not in ("open", "stopping"):
                        left.remove(leg)           # the broker stop closed it
                        continue
                    if not retired:
                        continue                   # couldn't check the leg: next round
                    if not leg.get("position_checked"):
                        if not await self._short_position_ok(s, leg):
                            if s["status"] == "error":
                                await store.save(s)
                                return
                            if leg["status"] not in ("open", "stopping"):
                                left.remove(leg)   # an unseen fill closed it
                            continue
                        leg["position_checked"] = True
                if leg["status"] not in ("open", "stopping"):
                    left.remove(leg)               # the broker stop closed it
                    continue
                remaining = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
                got, px, no_bid = await self._close_qty(s, leg, remaining, reason,
                                                        self.clock.now())
                if got:
                    self._add_exit(leg, got, px, by_order=True)
                if s["status"] == "error":
                    await store.save(s)
                    return
                if int(leg.get("exit_qty") or 0) >= int(leg["qty"]):
                    await self._finish_leg(s, leg, "closed", reason)
                    left.remove(leg)
                elif no_bid:
                    await self._log(f"{reason}: {leg['role']} has no bid; left to settle")
                    left.remove(leg)
                if got:
                    await store.save(s)
            if not left or self.clock.now() >= s["close_time"]:
                break
            await self.clock.sleep(self.p.close_retry_seconds)
        await store.save(s)
        await self._log(f"finished close attempts ({reason})", category="trade")

    def _daily_loss_limit(self, s: dict) -> float:
        """$ limit for the day: per-contract limit x the flies sized at entry."""
        return self.p.max_daily_loss_per_contract * max(1, int(s.get("contracts") or 1))

    async def _breach(self, s: dict, net: float) -> None:
        s["daily_loss_breached"] = True
        msg = (f"max_daily_loss breached on {s['session_date']}: P&L {net:.2f} <= "
               f"-{self._daily_loss_limit(s):.2f} (${self.p.max_daily_loss_per_contract:.0f} "
               f"x {s['contracts']} fly); new entries halted until cleared")
        await store.set_halt(msg, key=self.key)
        await store.save(s)
        await self._log(msg, level="error")
        await self._alert(f"{self._alert_prefix}_daily_loss", msg, {"pnl": net})

    async def _manage(self, s: dict) -> None:
        p = self.p
        close = s["close_time"]
        # XSP holds to cash settlement unless close_before_settlement is set.
        pre_close = p.close_before_settlement
        flatten_at = close - timedelta(minutes=p.flatten_minutes_before_close) if pre_close else None
        for leg in [l for l in self._legs_open(s) if l["status"] == "stopping"]:
            await self._stop_leg(s, leg)       # resume a stop interrupted by a restart
        last_sub = None
        last_close_check = None
        stale = False
        while True:
            confirm_soon = False
            if s["status"] == "error":
                return
            now = self.clock.now()
            # The Alpaca morning check can lower today's close after the row was made
            # (ADR-0027): monitor, flatten and settle off the earlier one, and save it
            # now so a crash before settlement leaves the right close for the read. A
            # calendar lookup costs ~70 us, so it runs every 30 s, not every 2 s pass.
            latest = None
            if last_close_check is None or (now - last_close_check).total_seconds() >= 30:
                last_close_check = now
                latest = self._session_close(s)
            if latest is not None and latest < close:
                close = s["close_time"] = latest
                if pre_close:
                    flatten_at = close - timedelta(minutes=p.flatten_minutes_before_close)
                await store.save(s)
                await self._log(f"session close moved earlier to {close:%H:%M} ET "
                                "(trading calendar)", level="warning")
            if now >= close or (flatten_at and now >= flatten_at):
                break
            open_legs = self._legs_open(s)
            if not open_legs:
                break
            if last_sub is None or (now - last_sub).total_seconds() >= 15:
                await self.feed.subscribe([l["symbol"] for l in open_legs] + [p.ticker])
                last_sub = now
            marks: dict[str, float] = {}
            newest = None
            newest_sym = None
            spot_now = self.feed.spot(p.ticker)
            for leg in open_legs:
                if s["status"] == "error":
                    return
                q = self.feed.quote(leg["symbol"])
                if q is not None:
                    if q.ts is not None and (newest is None or q.ts > newest):
                        newest, newest_sym = q.ts, leg["symbol"]
                    seen = self._spot_at_quote.get(leg["symbol"])
                    if (q.ts is not None and spot_now is not None
                            and (seen is None or seen[0] != q.ts)):
                        self._spot_at_quote[leg["symbol"]] = (q.ts, spot_now.price)
                    if L.quote_valid(q.bid, q.ask):
                        marks[leg["role"]] = L.mid(q.bid, q.ask)
                if leg["action"] == "SELL" and self._old_stop_refs(leg):
                    okey = (s.get("session_date"), leg["role"], "old_refs")
                    last = self._bs_polled.get(okey)
                    if last is None or (now - last).total_seconds() >= 30.0 - 1e-9:
                        self._bs_polled[okey] = now
                        await self._check_old_stop_refs(s, leg)
                        if s["status"] == "error":
                            return
                        if leg["status"] not in ("open", "stopping"):
                            continue
                if leg["status"] == "stopping":
                    await self._stop_leg(s, leg)        # retry the unfilled stop close
                elif leg["action"] == "SELL" and leg["status"] == "open" \
                        and self._broker_stop_working(leg):
                    key = (s.get("session_date"), leg["role"])
                    now_t = self.clock.now()
                    last = self._bs_polled.get(key)
                    woke = self._stream_saw_stop_change(leg)
                    if woke:
                        # Once per change: while REST lags the stream the same state would
                        # wake every 1 s tick (a read + a journal row per leg per second,
                        # over Alpaca's ~200/min). After one wake the poll takes over.
                        seen = (leg["broker_stop"].get("order_id"), woke)
                        if self._stream_woke.get(key) == seen:
                            woke = None
                        else:
                            self._stream_woke[key] = seen
                    if (woke or last is None or (now_t - last).total_seconds()
                            >= p.broker_stop_poll_seconds - 1e-9):
                        self._bs_polled[key] = now_t
                        if woke:
                            await self._log(f"trade stream: broker stop for {leg['role']} "
                                            f"{woke}; reading it back now")
                        await self._sync_broker_stop(s, leg)
                        if s["status"] == "error":
                            return
                    if leg["status"] != "open" or not self._broker_stop_working(leg):
                        self._backstop_since.pop(key, None)
                        continue
                    # Stub-offer guard: never leave the broker stop resting against a
                    # stubby book near its trigger; the app's guarded stop handles it.
                    stub = self._stub_quote(q, leg)
                    if stub:
                        self._backstop_since.pop(key, None)
                        await self._log(f"broker stop for {leg['role']} paused: {stub} near the "
                                        "trigger; the app's guarded stop is in charge", level="warning")
                        await self._retire_broker_stop(s, leg, pause=stub)
                        if s["status"] == "error":
                            return
                        continue
                    # Backstop: as soon as the app's own stop decision is confirmed (the
                    # same two-quote check as without broker stops), it takes over.
                    past = q is not None and L.stop_check(
                        q.bid, q.ask, q.age(now_t), leg["stop_level"], p.stop_trigger,
                        max_age=p.stop_max_quote_age, max_spread_abs=p.stop_max_spread_abs,
                        max_spread_pct=p.stop_max_spread_pct)[0]
                    if not past:
                        self._backstop_since.pop(key, None)
                        continue
                    since = self._backstop_since.setdefault(key, now_t)
                    confirm_soon = True
                    wait = max(p.broker_stop_backstop_seconds, p.stop_confirm_seconds)
                    if (now_t - since).total_seconds() >= wait - 1e-9:
                        self._backstop_since.pop(key, None)
                        await self._log(
                            f"backstop: {leg['role']} confirmed at/over its stop and the broker "
                            "stop hasn't fired; cancelling it and closing with the app",
                            level="warning")
                        await self._stop_leg(s, leg, q)
                elif leg["action"] == "SELL" and leg["status"] == "open":
                    key = (s.get("session_date"), leg["role"])
                    if (leg.get("broker_stop") or {}).get("status") == "paused":
                        await self._maybe_resume_broker_stop(s, leg, q)
                        if self._broker_stop_working(leg) or s["status"] == "error":
                            continue
                    elif (leg.get("broker_stop") or {}).get("status") == "unresolved":
                        # Unknown placement: look it up by its client id every few
                        # seconds; the app's own stop below keeps the leg meanwhile.
                        rkey = key + ("resolve",)
                        last = self._bs_polled.get(rkey)
                        now_t = self.clock.now()
                        # Every 2 s through the lookup window, then backing off to 30 s.
                        n = int((leg.get("broker_stop") or {}).get("lookups") or 0)
                        poll = p.broker_stop_lookup_poll_seconds
                        every = max(poll, min(30.0, poll * 2 ** max(0, n - 5)))
                        if last is None or (now_t - last).total_seconds() >= every - 1e-9:
                            self._bs_polled[rkey] = now_t
                            await self._resolve_broker_stop(s, leg)
                            if s["status"] == "error":
                                return
                            if self._broker_stop_working(leg) or leg["status"] != "open":
                                continue
                    past = q is not None and L.stop_check(
                        q.bid, q.ask, q.age(self.clock.now()), leg["stop_level"],
                        p.stop_trigger, max_age=p.stop_max_quote_age,
                        max_spread_abs=p.stop_max_spread_abs,
                        max_spread_pct=p.stop_max_spread_pct)[0]
                    await self._watch_held_stop(s, leg, q, key,
                                                self._moved_since_quote(leg["symbol"], spot_now))
                    if not past:
                        self._stop_seen.pop(key, None)
                    elif key not in self._stop_seen:
                        self._stop_seen[key] = self.clock.now()   # confirm on a later check
                        confirm_soon = True
                    elif ((self.clock.now() - self._stop_seen[key]).total_seconds()
                          >= p.stop_confirm_seconds - 1e-9):
                        self._stop_seen.pop(key, None)
                        await self._stop_leg(s, leg, q)
                    else:
                        confirm_soon = True
            # Feed liveness: option legs send events only on change, so a quiet position
            # isn't an outage. The feed counts as alive while EITHER the newest option
            # quote OR the underlying's trades (which tick every second in the session)
            # are fresh; both silent = a real outage, and the stops are blind.
            now = self.clock.now()
            age = None if newest is None else (now - newest).total_seconds()
            spot_age = None if spot_now is None else spot_now.age(now)
            quotes_fresh = age is not None and age <= p.feed_stale_alert_seconds
            # Underlying trades prove the feed is alive only while it hasn't moved since
            # the newest option quote: quiet legs in a quiet market are fine, but option
            # quotes that stay frozen through a move mean they are dead (option-only
            # outage, e.g. a lost subscription), so the stops are blind.
            spot_vouches = (spot_age is not None and spot_age <= p.feed_stale_alert_seconds
                            and not self._moved_since_quote(newest_sym, spot_now))
            if not (quotes_fresh or spot_vouches):
                if not stale:
                    stale = True
                    msg = (f"market data stale (option quotes {age}s, {p.ticker} {spot_age}s); "
                           "stops are blind until data resumes")
                    await self._log(msg, level="warning")
                    await self._alert(f"{self._alert_prefix}_stale", msg)
            elif stale:
                stale = False
                await self._log("option quotes fresh again; stop monitoring resumed")
            if not s.get("daily_loss_breached"):
                mtm = L.mark_to_market(s["legs"], marks, p.multiplier)
                if mtm is not None:
                    net = mtm + float(s["extra_pnl"]) - float(s["fees"])
                    if net <= -self._daily_loss_limit(s):
                        await self._breach(s, net)
                        if p.flatten_on_daily_loss:
                            await self._flatten(s, "daily_loss")
                            break
            delay = min(p.monitor_interval, p.stop_confirm_seconds) if confirm_soon else p.monitor_interval
            remaining = ((flatten_at or close) - self.clock.now()).total_seconds()
            if remaining > 0:
                await self.clock.sleep(min(delay, remaining))
        if s["status"] == "error":
            return
        for leg in self._legs_open(s):
            if self._broker_stop_working(leg):
                await self._sync_broker_stop(s, leg)      # a last fill before the close
        await self._finish_stop_closes(s)
        await self._await_broker_stops_after_close(s)
        for leg in self._legs_open(s):
            if leg["status"] == "stopping":
                await self._log(f"stop close for {leg['role']} incomplete at the end of "
                                f"monitoring ({leg.get('exit_qty') or 0}/{leg['qty']}); the "
                                "remainder is flattened or goes to broker expiry", level="warning")
        if flatten_at and self.clock.now() >= flatten_at and self._legs_open(s):
            await self._flatten(s, "pre_settlement")
        if s["status"] != "open":
            return
        await self._settle(s)

    async def _await_broker_stops_after_close(self, s: dict) -> None:
        """Alpaca expires a DAY broker stop a few seconds after the close (16:00:10 on
        2026-12-08), after the app's last in-session read. Keep reading any stop still
        "working" every broker_stop_poll_seconds until Alpaca shows it terminal, for up to
        broker_stop_close_wait_seconds, so a late fill is booked before settlement and the
        record ends "expired" instead of staying "working"."""
        p = self.p
        if s["status"] != "open" or not s.get("close_time") or self.clock.now() < s["close_time"]:
            return
        deadline = self.clock.now() + timedelta(seconds=p.broker_stop_close_wait_seconds)
        while True:
            working = [l for l in self._legs_open(s) if self._broker_stop_working(l)]
            if not working:
                return
            for leg in working:
                await self._sync_broker_stop(s, leg)
                if s["status"] == "error":
                    return
            working = [l for l in self._legs_open(s) if self._broker_stop_working(l)]
            if not working:
                return
            remaining = (deadline - self.clock.now()).total_seconds()
            if remaining <= 0:
                for leg in working:
                    await self._log(
                        f"broker stop {leg['broker_stop']['order_id']} for {leg['role']} still "
                        f"working {p.broker_stop_close_wait_seconds:g}s after the close; "
                        "settlement goes ahead (read it back if it later shows a fill)",
                        level="warning")
                return
            await self.clock.sleep(min(p.broker_stop_poll_seconds, remaining))

    # ------------------------------------------------------------------ settlement
    def _session_close(self, s: dict) -> datetime:
        """The close the settlement read and its deadline run from: the shared calendar's
        (ADR-0027), which the Alpaca morning check can lower after the session row was
        made, so the earlier of it and the stored close. The live restart window is
        close + 65 min off the same shared close (ADR-0007), so the two agree. When the
        calendar has no answer (a failed build with no good one, out of range) the
        stored close stands."""
        stored = s.get("close_time")
        d = s["session_date"]
        try:
            shared = cal.close_time(d)
        except Exception:  # noqa: BLE001 — a calendar fault never skips the settlement read
            if d not in self._close_lookup_failing:          # once per failing episode
                self._close_lookup_failing.add(d)
                logger.exception("trading calendar close lookup failed for %s; using the "
                                 "stored close until it recovers", d)
            shared = None
        else:
            if d in self._close_lookup_failing:
                self._close_lookup_failing.discard(d)
                logger.warning("trading calendar close lookup recovered for %s", d)
        if stored is None or shared is None:
            return stored or shared
        return min(stored, shared)

    async def _settle(self, s: dict) -> None:
        if not self._legs_open(s):
            await self._complete(s, None)
            return
        close = s["close_time"] = self._session_close(s)
        await self._sleep_until(close + timedelta(seconds=self.p.settlement_delay_seconds))
        deadline = close + timedelta(minutes=self.p.settlement_timeout_minutes)
        while True:
            px = await self.feed.settlement_price(self.p.ticker, s["session_date"], close,
                                                  self.clock.now())
            if px is not None:
                break
            if self.clock.now() >= deadline:
                s["reason"] = "settlement price unavailable; will settle on a later start"
                await store.save(s)
                await self._log(f"{s['session_date']}: {s['reason']}", level="error")
                await self._alert(f"{self._alert_prefix}_settlement", s["reason"])
                return
            await self.clock.sleep(15.0)
        await self._apply_settlement(s, px)

    async def _apply_settlement(self, s: dict, px: float) -> None:
        """Book every open leg at intrinsic against the settlement value."""
        for leg in self._legs_open(s):
            remaining = int(leg["qty"]) - int(leg.get("exit_qty") or 0)
            iv = L.intrinsic(leg["right"], leg["strike"], px)
            self._record_fill(s, leg, "BUY" if leg["action"] == "SELL" else "SELL",
                              remaining, iv, None, "settle", fee=False)
            self._add_exit(leg, remaining, iv, by_order=False)
            await self._finish_leg(s, leg, "settled", "settlement")
        s["settlement_price"] = px
        await self._complete(s, px)

    async def _complete(self, s: dict, px: float | None) -> None:
        """Book a session whose legs all closed by order (stops, flatten) or by cash
        settlement at ``px``."""
        legs = [l for l in s["legs"] if int(l.get("qty") or 0) > 0]
        leg_pnl = sum(float(l.get("pnl") or 0) for l in legs)
        leg_fees = sum(float(l.get("fees") or 0) for l in legs)
        other_fees = float(s["fees"]) - leg_fees
        s["realized_pnl"] = round(leg_pnl + float(s["extra_pnl"]) - other_fees, 2)
        s["status"] = "settled" if px is not None else "closed"
        s["closed_time"] = self.clock.now()
        states = await store.trade_states([l["trade_id"] for l in legs if l.get("trade_id")])
        prior = s.get("reconciliation") or {}
        s["reconciliation"] = reconcile_session(s, states) | {
            k: prior[k] for k in ("fund", "recenters", "entry_waiting", "settlement",
                                  "account")
            if prior.get(k)}
        if (px is not None and s.get("mode") == "alpaca_paper"
                and "settlement" not in s["reconciliation"]
                and any(f.get("kind") == "settle" for f in s.get("fills") or [])):
            # Booked at the app's own index read; trued up to Alpaca's official cash
            # (OPCSH) the next day (_true_up_settlement).
            s["reconciliation"]["settlement"] = {"app_px": px, "status": "provisional"}
        if hasattr(self.ex, "check_positions") and s.get("mode") == "alpaca_paper":
            # Cash settlement is not an order: Alpaca still shows the settled legs until
            # it posts the settlement (~21:00 ET; visible the next day on paper), so the
            # app's order fills are compared with the session's own order fills.
            issues = await self.ex.check_positions(self._expected_broker(s))
            # A failed read is not a mismatch: retry, so one blip at the close never
            # halts the next entry with a false "unbooked fill" reason.
            for _ in range(max(0, int(self.p.eod_check_retries))):
                if not _unreadable(issues):
                    break
                await self.clock.sleep(self.p.eod_check_retry_seconds)
                issues = await self.ex.check_positions(self._expected_broker(s))
            rec = s["reconciliation"]
            rec["broker"] = {"checked": "Alpaca app-owned fills vs session order fills",
                             "issues": issues,
                             "note": "cash settlement posts ~21:00 ET (OPCSH/OPEXP; "
                                     "visible the next day on the account)"}
            rec["issues"] = rec["issues"] + [f"broker: {i}" for i in issues]
            rec["ok"] = rec["ok"] and not issues
            if issues and _unreadable(issues):
                # Still unreadable after the retries: user decision (2026-12-09) is ALERT
                # ONLY: say exactly what happened, never halt, never "never booked".
                rec["unverified"] = (f"{s['session_date']}: couldn't verify the day's "
                                     f"fills: {'; '.join(issues)}")
                await self._log(rec["unverified"], level="error", category="action",
                                data={"issues": issues})
            elif issues:
                # User decision (2026-12-09): a fill Alpaca has on this day's legs that the
                # session never booked halts the fly before the next entry, until a human
                # clears it. Nothing is closed automatically.
                named = await self._unbooked_fills(s)
                what = "; ".join(named) if named else (
                    "; ".join(issues) + " (order id not identified)")
                msg = (f"{s['session_date']}: end-of-day check: Alpaca shows fill(s) the "
                       f"session never booked: {what}; halted before the next entry "
                       "until a human clears it")
                rec["halt"] = msg
                await store.set_halt(msg, key=self.key)
                await self._log(msg, level="error", category="action",
                                data={"issues": issues, "unbooked": named})
        await store.save(s)
        rec = s["reconciliation"]
        await self._log(
            f"{s['session_date']}: {s['status'].upper()}"
            + (f" at {self.p.ticker} {px:.2f}" if px is not None else "")
            + f": realized ${s['realized_pnl']:.2f} (fees ${s['fees']:.2f}); "
            f"reconciliation {'OK' if rec['ok'] else 'MISMATCH'}", category="trade",
            level="info" if rec["ok"] else "error",
            data={"realized_pnl": s["realized_pnl"], "settlement_price": px,
                  "legs": [{k: l.get(k) for k in ("role", "strike", "qty", "entry_price",
                                                  "exit_price", "exit_reason", "pnl")}
                           for l in legs], "reconciliation": rec})
        if rec.get("unverified"):
            await self._alert(f"{self._alert_prefix}_recon_unverified",
                              f"{self.p.ticker} fly: {rec['unverified']} (no halt; the next "
                              "entry goes ahead)", rec)
        elif not rec["ok"]:
            await self._alert(f"{self._alert_prefix}_recon", f"{self.p.ticker} fly end-of-day reconciliation mismatch",
                              rec)


def _unreadable(issues: list[str]) -> bool:
    """check_positions fails closed with an "Alpaca ledger unreadable" issue."""
    return any(str(i).startswith("Alpaca ledger unreadable") for i in issues)


def _unbooked_note(o: dict, symbol: str) -> str:
    from app.strategies.iron_fly.alpaca_executor import filled_qty
    side = str(o.get("side") or "?").lower()
    return f"{symbol} {side} {filled_qty(o)} (order {o.get('id')})"


def reconcile_session(s: dict, trade_states: dict[int, dict]) -> dict:
    """End-of-day check of the session against its own fill ledger and TradeRecords.
    In sim mode there is no broker statement to compare against, so this is internal
    consistency only (stated in ``scope``)."""
    issues = []
    legs = [l for l in s["legs"] if int(l.get("qty") or 0) > 0]
    for l in legs:
        if l.get("status") not in TERMINAL_LEG:
            issues.append(f"{l['role']} not closed (status {l.get('status')})")
    net: dict[str, int] = {}
    for f in s.get("fills") or []:
        sign = -1 if f["side"] == "SELL" else 1
        net[f["symbol"]] = net.get(f["symbol"], 0) + sign * int(f["qty"])
    for sym, q in net.items():
        if q != 0:
            issues.append(f"fill ledger not flat for {sym}: {q:+d}")
    fee_sum = round(sum(float(f.get("fee") or 0) for f in s.get("fills") or []), 4)
    if abs(fee_sum - float(s.get("fees") or 0)) > 0.005:
        issues.append(f"fees {s.get('fees')} != fill ledger {fee_sum}")
    for l in legs:
        st = trade_states.get(l.get("trade_id"))
        if st is None:
            issues.append(f"{l['role']} has no TradeRecord")
        elif st["status"] != "closed":
            issues.append(f"{l['role']} TradeRecord still {st['status']}")
        elif st["pnl"] is not None and abs(float(st["pnl"]) - float(l.get("pnl") or 0)) > 0.01:
            issues.append(f"{l['role']} TradeRecord pnl {st['pnl']} != leg pnl {l.get('pnl')}")
    return {"ok": not issues, "issues": issues,
            "scope": "internal: legs vs fill ledger vs TradeRecords"}


def _params_dict(p: IronFlyParams) -> dict:
    """The params as JSON-safe values for the journal (times as "HH:MM", dates and
    datetimes as ISO strings): a date param (settlement_trueup_since) once made the
    worker-start event fail to save."""
    from dataclasses import asdict
    from datetime import time as dtime
    d = asdict(p)
    for k, v in d.items():
        if isinstance(v, dtime):
            d[k] = v.strftime("%H:%M")
        elif isinstance(v, (date, datetime)):
            d[k] = v.isoformat()
    return d


def _acct_label() -> str:
    from app.broker.account_mode import account_label
    return account_label()
