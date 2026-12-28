"""A record of range-edge's real prices, one file a day, while the strategy is off
(ADR-0032 section 5). Read-only: it has no order code, makes no request to Alpaca, and
nothing it writes is a trade.

It must never slow the main QQQ spread's entry:
* until the main spread's entry is finished, or its day is over, it only reads the main
  spread's saved row, from START_DELAY after 10:30. It makes no call on the shared quote
  stream: a subscribe that fails there drops the connection, the main spread's quotes
  included, and one that waits holds up the main spread's own after a reconnect;
* it asks for no candles (the app fetches those one at a time) and no option chain. The
  first hour's high and low come from the main spread's saved signal;
* prices are read from the shared quote cache only. Subscribing runs beside it, so a
  quote that fails or hangs costs a sample here and nothing anywhere else;
* an error ends that day's record, logged once. It never reaches the app.

``scripts/range_edge_report.py`` reads the files."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from pathlib import Path
from zoneinfo import ZoneInfo

from app.strategies.qqq_range_edge import rule

logger = logging.getLogger("trading.qqq_range_edge.record")
ET = ZoneInfo("America/New_York")

FORMAT = 1
MAIN_KEY = "qqq_credit_spread"
FOLDER = "range_edge"                       # under the app's data folder
START_DELAY = timedelta(seconds=3)          # after 10:30: the main spread reads and writes first
ENTRY_WINDOW = timedelta(minutes=2)         # quotes until 10:32:00
CLOSE_CHECK = timedelta(minutes=15)         # 15:45, when Alpaca may start closing
CLOSE_LEAD = timedelta(seconds=10)          # subscribed again this long before it
MAIN_DEADLINE = time_of_day(15, 0)          # the main spread enters until then
SUBSCRIBE_EVERY = 5.0                       # seconds: asked again after a dropped connection
MAX_QUOTE_AGE = 30.0                        # seconds; as the main spread
NEAR = 0.005                                # Alpaca's "within about 0.5%" of the short strike


class RealClock:
    def now(self) -> datetime:
        return datetime.now(ET)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class Quotes:
    """The app's shared quote stream: subscribe beside, read from the cache.

    A call on the stream is never given up. Cancelled during a connect, it leaves a second
    connection behind; cancelled while a channel opens, it leaves every later subscribe
    waiting without a limit, the main spread's too. The stream and its SDK have limits."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._next = 0.0

    @staticmethod
    def _stream():
        from app.tastytrade.streamer import get_streamer
        return get_streamer()

    def want(self, symbols: list[str]) -> None:
        """Make sure these are subscribed. Returns at once."""
        if (self._task is not None and not self._task.done()) or time.monotonic() < self._next:
            return
        self._next = time.monotonic() + SUBSCRIBE_EVERY
        self._task = asyncio.create_task(self._subscribe(list(symbols)),
                                         name="range-edge-subscribe")

    async def _subscribe(self, symbols: list[str]) -> None:
        try:
            st = self._stream()
            await st._ensure()
            for read, s in [(st.trade_price, "QQQ"), *((st.quote, s) for s in symbols)]:
                if not st._alive():          # a failed subscribe dropped it: next try
                    return
                await read(s, timeout=0.0)
        except Exception as exc:  # noqa: BLE001 - no quote is a missing sample, not a fault
            logger.debug("range-edge record: subscribe failed (%s)", type(exc).__name__)

    def quote(self, symbol: str) -> dict | None:
        q, at = self._stream().cached_quote(symbol)
        if not q or at is None:
            return None
        return {"bid": q.get("bid"), "ask": q.get("ask"), "bid_size": q.get("bid_size"),
                "ask_size": q.get("ask_size"), "age": round(time.time() - at, 1)}

    def price(self) -> dict | None:
        """QQQ's last trade."""
        px, at = self._stream().cached_trade("QQQ")
        return None if not px or at is None else {"price": px, "age": round(time.time() - at, 1)}

    async def close(self) -> None:
        """Only at shutdown."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


# --- pure ---------------------------------------------------------------------------------------
def quote_name(day: date, right: str, strike: float) -> str:
    """The quote stream's name for a contract, e.g. ``.QQQ261228P625``."""
    return f".QQQ{day:%y%m%d}{right}{strike:g}"


def spread(short: dict | None, long: dict | None) -> dict:
    """One spread's quotes. ``usable``: both legs fresh, with a bid and an ask that make sense.
    ``natural`` (short bid - long ask) is what selling it now would bring."""
    def good(q):
        return (q is not None and q["bid"] is not None and q["ask"] is not None
                and 0 <= q["bid"] <= q["ask"] and q["ask"] > 0 and q["age"] <= MAX_QUOTE_AGE)
    out = {"short": short, "long": long, "usable": good(short) and good(long),
           "natural": None, "mid": None, "to_close": None}
    if out["usable"]:
        out.update(natural=round(short["bid"] - long["ask"], 2),
                   mid=round((short["bid"] + short["ask"] - long["bid"] - long["ask"]) / 2, 4),
                   to_close=round(short["ask"] - long["bid"], 2))
    return out


def cost_at_expiry(right: str, short: float, price: float) -> float:
    """What a one-dollar-wide spread costs its seller at expiry, 0 to 1, per share."""
    past = short - price if right == "P" else price - short
    return round(min(max(past, 0.0), rule.STEP), 4)


def entry_finished(status: str, data: dict) -> bool:
    """The main spread isn't waiting to enter, has no entry order working, and none whose end
    it still has to confirm: it no longer needs the quote stream to get in."""
    return (status not in ("pending", "entering") and not data.get("entry_working")
            and not data.get("unsettled"))


def entry_deadline(closed: datetime) -> datetime:
    """Until when the main spread may enter (its runner's ``_entry_deadline``; loading that
    would load the order code): 15:00, or its final close, 12:50 on a half day."""
    from app.config import get_settings
    final = closed - timedelta(seconds=get_settings().qqq_spread_final_close_seconds)
    return min(datetime.combine(closed.date(), MAIN_DEADLINE, ET), final)


# --- the main spread's row -------------------------------------------------------------------------
async def main_row(day: date) -> tuple[str, dict] | None:
    """(status, data) of the main spread's day, read directly: its own store loads the order
    ledger, which loads the Alpaca client."""
    from sqlalchemy import select

    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession as S
    async with session_scope() as db:
        row = (await db.execute(select(S.status, S.data).where(
            S.strategy_key == MAIN_KEY, S.session_date == day))).first()
    return (row[0], dict(row[1] or {})) if row else None


def late_start_limit() -> timedelta:
    """How long after 10:30 the main spread may still start its day."""
    from app.config import get_settings
    return timedelta(minutes=get_settings().qqq_spread_grace_minutes)


def session(day: date) -> tuple[datetime, datetime] | None:
    from app.services import trading_calendar as tc
    opened, closed = tc.session_open(day), tc.session_close(day)
    return (opened.astimezone(ET), closed.astimezone(ET)) if opened and closed else None


def folder() -> Path:
    from app.config import get_settings
    return Path(get_settings().history_cache_dir) / FOLDER


# --- the file -----------------------------------------------------------------------------------
def load(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def save(path: Path, record: dict) -> None:
    """Replaced in one step: a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(record))
    os.replace(tmp, path)


# --- one day -----------------------------------------------------------------------------------
class DayRecord:
    def __init__(self, day: date, opened: datetime, closed: datetime, *, clock, quotes,
                 where: Path, row=main_row, late_limit: timedelta | None = None) -> None:
        self.day, self.closed = day, closed
        self.entry = opened + timedelta(hours=1)
        self.clock, self.quotes, self.row = clock, quotes, row
        self.late_limit = late_start_limit() if late_limit is None else late_limit
        self.path = where / f"{day.isoformat()}.json"
        # A restart goes on with the day's file.
        self.rec = load(self.path) or {"format": FORMAT, "day": day.isoformat(),
                                       "close": closed.strftime("%H:%M"), "state": "started"}

    async def _until(self, t: datetime) -> None:
        while (left := (t - self.clock.now()).total_seconds()) > 0:
            await self.clock.sleep(min(left, 60.0))      # short steps: the Mac may sleep

    async def _save(self) -> None:
        await asyncio.to_thread(save, self.path, self.rec)

    async def run(self) -> None:
        if self.rec["state"] != "started":
            return
        try:
            await self._run()
        except Exception as exc:
            self.rec.update(state="error", error=type(exc).__name__)
            await self._save()
            raise

    async def _run(self) -> None:
        await self._until(self.entry + START_DELAY)
        signal = await self._main_signal()
        if signal is None:
            self.rec["state"] = "no signal"
            await self._save()
            return
        right, day = signal["right"], self.day
        main_short = float(signal["short_strike"])
        s = rule.strikes(right, float(signal["first_hour_high"]),
                         float(signal["first_hour_low"]), main_short)
        self.rec.update(
            right=right, first_hour_high=signal["first_hour_high"],
            first_hour_low=signal["first_hour_low"], strikes={**asdict(s), "moved": s.moved},
            main={"short": main_short, "long": float(signal["long_strike"])})
        legs = {"edge": (s.short, s.long), "main": (main_short, float(signal["long_strike"]))}
        names = {who: tuple(quote_name(day, right, k) for k in pair) for who, pair in legs.items()}
        wanted = [n for pair in names.values() for n in pair]

        def sample() -> dict:
            self.quotes.want(wanted)
            return {"at": self.clock.now().strftime("%H:%M:%S"),
                    **{who: spread(*(self.quotes.quote(n) for n in pair))
                       for who, pair in names.items()}}

        if "entry" not in self.rec:
            samples = []
            while self.clock.now() < self.entry + ENTRY_WINDOW:
                samples.append(sample())
                await self.clock.sleep(1.0)
            self.rec["entry"] = samples          # empty when main finished after 10:32
            await self._save()

        check = self.closed - CLOSE_CHECK
        if "before_close" not in self.rec and self.clock.now() <= check:
            await self._until(check - CLOSE_LEAD)
            self.quotes.want(wanted)
            await self._until(check)
            px = self.quotes.price()
            self.rec["before_close"] = {
                **sample(), "qqq": px,
                "near": None if px is None or px["age"] > MAX_QUOTE_AGE else abs(px["price"] - s.short) <= NEAR * px["price"]}
            await self._save()

        elif "before_close" not in self.rec:
            entering = (self.rec.get("main_was_entering")
                        and self.rec["main_finished"] > check.strftime("%H:%M:%S"))
            self.rec.setdefault("no_check", "entering" if entering else "not running")

        if self.clock.now() < self.closed:
            await self._until(self.closed)
            px = self.quotes.price()
            if px is not None and px["age"] <= MAX_QUOTE_AGE:
                self.rec["expiry"] = {
                    "qqq": px, "edge": cost_at_expiry(right, s.short, px["price"]),
                    "own_strikes": cost_at_expiry(right, s.own_short, px["price"]),
                    "main": cost_at_expiry(right, main_short, px["price"])}
        # Without "expiry", QQQ's price at the close wasn't seen (a restart, or no fresh trade).
        self.rec["state"] = "done"
        await self._save()

    async def _main_signal(self) -> dict | None:
        """The main spread's saved signal, once its entry is finished or its day is over."""
        while True:
            row = await self.row(self.day)
            now = self.clock.now()
            # Past its deadline, only an order whose end was never confirmed is left. On a
            # half day that is after the check before the close, which is then left out.
            over = now >= max(entry_deadline(self.closed),
                              self.closed - CLOSE_CHECK - timedelta(minutes=1))
            if row is not None and (entry_finished(*row) or over):
                self.rec["main_status"], data = row
                self.rec.setdefault("main_finished", now.strftime("%H:%M:%S"))    # the first
                return data.get("signal")
            if row is not None and "main_finished" not in self.rec:
                self.rec["main_was_entering"] = True      # seen, not guessed after a restart
            if row is None and (over or now > self.entry + self.late_limit + START_DELAY):
                self.rec["main_status"] = None              # it can't start any more today
                return None
            await self.clock.sleep(1.0 if now < self.entry + ENTRY_WINDOW else 15.0)


# --- the background task -----------------------------------------------------------------------
def next_day(now: datetime) -> tuple[date, datetime, datetime] | None:
    for n in range(0, 11):
        d = now.date() + timedelta(days=n)
        if (times := session(d)) is not None and now < times[1]:
            return d, *times
    return None


async def run(clock=None, quotes=None, where: Path | None = None) -> None:
    """Every trading day, for as long as the live service runs. Never raises, and logs at
    most one error a day."""
    clock = clock or RealClock()
    done: date | None = None                 # tried: an error ends that day's record
    logged: date | None = None
    q = quotes or Quotes()
    try:
        while True:
            try:
                found = next_day(clock.now())
                if found is not None and found[0] != done:
                    day, opened, closed = found
                    while (left := (opened - clock.now()).total_seconds()) > 0:
                        await clock.sleep(min(left, 300.0))
                    done = day
                    await DayRecord(day, opened, closed, clock=clock, quotes=q,
                                    where=where or folder()).run()
            except Exception:  # noqa: BLE001 - never into the app
                if logged != (today := clock.now().date()):
                    logged = today
                    logger.exception("Range-edge price record: nothing more today")
            await clock.sleep(300.0)
    finally:                                 # shutdown
        await q.close()
