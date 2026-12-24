"""Pure rules of the QQQ first-hour credit spread, ported from the external runner
(``~/live_system_maintenance/live/live_strategy.py`` and the backtester it imports).
The in-app strategy has no model exit: it holds to the 15:50 flat close.

Everything here is deterministic and network-free so it can be checked for parity
against the runner. Bars are the app's candle dicts:
``{"time": epoch_ms (bar START), "open", "high", "low", "close", "volume"}``.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

ET = ZoneInfo("America/New_York")
TICKER = "QQQ"
WIDTH = 1.0          # $1-wide vertical
INCREMENT = 1.0      # QQQ 0DTE strike grid


# --------------------------------------------------------------------------- calendar
# The one NYSE calendar (ADR-0027, app.services.trading_calendar): explicit bounds to two
# years ahead, rebuilt on each ET date change, alerted 30 days before it runs out. Only
# its public functions - a day it has no data for fails closed (no plan, no trade).


@dataclass(frozen=True)
class SessionPlan:
    day: date
    open: datetime            # ET, aware
    close: datetime
    early_close: bool
    entry: datetime           # open + 1h  (10:30)
    final_close: datetime     # close - final_close_seconds (15:50)
    close_deadline: datetime  # close - close_deadline_seconds (15:55)


def session_plan(d: date, final_close_seconds: int = 600,
                 close_deadline_seconds: int = 300) -> SessionPlan | None:
    """Action times for a session, or None when the exchange is shut or the shared
    calendar has no data for ``d`` (fail closed)."""
    from app.services import trading_calendar as tc
    try:
        o, c = tc.session_open(d), tc.session_close(d)
    except Exception:  # noqa: BLE001 - a calendar failure must close the day, not crash
        return None
    if o is None or c is None:
        return None
    o, c = o.astimezone(ET), c.astimezone(ET)
    early = tc.is_early_close(d)
    return SessionPlan(d, o, c, early, o + timedelta(hours=1),
                       c - timedelta(seconds=final_close_seconds),
                       c - timedelta(seconds=close_deadline_seconds), )


def next_session_day(d: date) -> date | None:
    """The next exchange session after ``d`` (when an expiry books), or None."""
    for n in range(1, 11):
        nxt = d + timedelta(days=n)
        if session_plan(nxt) is not None:
            return nxt
    return None


def within_grace(target: datetime, now: datetime, grace_minutes: int) -> bool:
    """True only from the scheduled moment until ``grace_minutes`` after it."""
    delta = now - target
    return timedelta(0) <= delta <= timedelta(minutes=grace_minutes)


# --------------------------------------------------------------------------- symbols
def occ_symbol(day: date, right: str, strike: float, symbol: str = TICKER) -> str:
    """Unpadded OCC: root + YYMMDD + P/C + strike*1000 in 8 digits (Alpaca format)."""
    assert right in {"P", "C"} and strike > 0
    return f"{symbol}{day:%y%m%d}{right}{int(round(strike * 1000)):08d}"


# --------------------------------------------------------------------------- signal
@dataclass
class Signal:
    ticker: str
    session_date: str
    right: str                 # 'P' sells a put spread, 'C' a call spread
    short_strike: float
    long_strike: float
    short_symbol: str          # unpadded OCC
    long_symbol: str
    spot_at_entry: float
    first_hour_open: float
    first_hour_close: float
    first_hour_high: float
    first_hour_low: float
    first_hour_range: float
    first_hour_body: float
    first_hour_volume: float
    first_hour_vwap: float
    early_close: int
    weekday: int

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Signal":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__})


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _window(bars: list[dict], start: datetime, end: datetime) -> list[dict]:
    lo, hi = _ms(start), _ms(end)
    rows = sorted((b for b in bars if lo <= int(b["time"]) < hi), key=lambda b: b["time"])
    out, seen = [], set()
    for b in rows:                      # one bar per minute (latest wins)
        m = int(b["time"]) // 60000
        if m in seen:
            out[-1] = b
        else:
            seen.add(m)
            out.append(b)
    return out


def first_hour_signal(bars: list[dict], plan: SessionPlan,
                      ticker: str = TICKER) -> tuple[Signal | None, str | None]:
    """The backtested first-hour rules on today's completed hour (runner parity):
    >=56 valid minutes with both endpoints, colour from close vs open, flat skipped,
    short strike rounded away from spot onto the grid."""
    open_ts, entry_ts = plan.open, plan.entry
    hour = _window(bars, open_ts, entry_ts)
    if len(hour) < 56:
        return None, "incomplete_first_hour"
    first, last = hour[0], hour[-1]
    if int(first["time"]) > _ms(open_ts) or int(last["time"]) < _ms(entry_ts - timedelta(minutes=1)):
        return None, "missing_first_or_last_hour_minute"
    try:
        values = np.array([[float(b[k]) for k in ("open", "high", "low", "close", "volume")]
                           for b in hour], dtype=float)
    except (TypeError, ValueError, KeyError):
        return None, "invalid_first_hour"
    if not np.isfinite(values).all() or (values[:, :4] <= 0).any() or (values[:, 4] < 0).any():
        return None, "invalid_first_hour"

    weights = values[:, 4]
    typical = (values[:, 1] + values[:, 2] + values[:, 3]) / 3
    traded = float(weights.sum())
    vwap = float((typical * weights).sum() / traded) if traded > 0 else float("nan")

    f_open, l_close = float(first["open"]), float(last["close"])
    if l_close == f_open:
        return None, "flat_first_hour"
    right = "P" if l_close > f_open else "C"

    step = INCREMENT
    short = float((math.floor(l_close / step + 1e-7) if right == "P"
                   else math.ceil(l_close / step - 1e-7)) * step)
    long = short - WIDTH if right == "P" else short + WIDTH
    if long <= 0:
        return None, "nonpositive_long_strike"
    spot = l_close
    if (spot - short if right == "P" else short - spot) <= 0:
        return None, "short_strike_itm_at_entry"

    expiry = plan.day
    low, high = float(values[:, 2].min()), float(values[:, 1].max())
    return Signal(
        ticker=ticker, session_date=expiry.isoformat(), right=right,
        short_strike=short, long_strike=long,
        short_symbol=occ_symbol(expiry, right, short, ticker),
        long_symbol=occ_symbol(expiry, right, long, ticker),
        spot_at_entry=spot, first_hour_open=f_open, first_hour_close=l_close,
        first_hour_high=high, first_hour_low=low, first_hour_range=high - low,
        first_hour_body=abs(l_close - f_open), first_hour_volume=float(weights.sum()),
        first_hour_vwap=vwap, early_close=int(plan.early_close),
        weekday=expiry.weekday()), None


# --------------------------------------------------------------------------- prices
def spread_limit_credit(quotes: dict, short_occ: str, long_occ: str,
                        offset: float = 0.0) -> tuple[float | None, str | None]:
    """Mid credit for the vertical: short mid - long mid - offset (runner parity)."""
    short, long = quotes.get(short_occ), quotes.get(long_occ)
    if not short or not long or short.get("mid") is None or long.get("mid") is None:
        return None, "missing_option_quote"
    credit = round(short["mid"] - long["mid"] - offset, 4)
    if credit <= 0:
        return None, "nonpositive_credit_at_mid"
    return credit, None


# --- the mid rule (user decision 2026-12-08, ADR-0010): every try is priced at the
# CURRENT mid (final rule: no concession at all; the schedule is kept as a setting).
def _ceil_cent(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def _floor_cent(x: float) -> float:
    return math.floor(round(x * 100, 6)) / 100


def mid_credit(quotes: dict, short_occ: str, long_occ: str) -> float | None:
    """The vertical's current mid credit (short mid - long mid), unrounded."""
    short, long = quotes.get(short_occ), quotes.get(long_occ)
    if not short or not long or short.get("mid") is None or long.get("mid") is None:
        return None
    return float(short["mid"]) - float(long["mid"])


def natural_credit(quotes: dict, short_occ: str, long_occ: str) -> float | None:
    """The vertical's natural (takeable) credit: sell the short at its bid, buy the long
    at its ask. None when a quote is missing or invalid."""
    short, long = quotes.get(short_occ), quotes.get(long_occ)
    if not short or not long:
        return None
    sb, la = short.get("bid"), long.get("ask")
    if sb is None or la is None or not math.isfinite(float(sb)) or not math.isfinite(float(la)):
        return None
    return float(sb) - float(la)


def natural_entry_limit(natural: float, min_credit: float) -> float:
    """Entry credit limit at the natural (user decision 2026-12-10): the natural credit,
    rounded down to the cent, never below the strategy's min credit."""
    return max(round(min_credit, 2), _floor_cent(natural))


def mid_debit(quotes: dict, short_occ: str, long_occ: str) -> float | None:
    """The vertical's current mid debit to close, (ask+bid short - ask+bid long) / 2,
    or None when a quote is missing or invalid."""
    short, long = quotes.get(short_occ), quotes.get(long_occ)
    if not short or not long:
        return None
    values = [short.get("bid"), short.get("ask"), long.get("bid"), long.get("ask")]
    if any(v is None or not math.isfinite(float(v)) or float(v) < 0 for v in values):
        return None
    sb, sa, lb, la = map(float, values)
    if sa < sb or la < lb or sa <= 0:
        return None
    return max(0.0, (sb + sa - lb - la) / 2)


def concession(attempt: int, steps: tuple[float, ...]) -> float:
    """How far try ``attempt`` (0-based) prices from the mid: ``steps[attempt]``, the
    last step repeating (final rule 2026-12-08: (0.0,), the exact mid)."""
    if not steps:
        return 0.0
    return round(float(steps[min(max(0, attempt), len(steps) - 1)]), 4)


def mid_entry_limit(mid: float, give: float, min_credit: float) -> float:
    """Credit limit: mid - give, rounded UP to the cent (toward the mid, so the
    concession never exceeds ``give``); never below ``min_credit``."""
    return max(round(min_credit, 2), _ceil_cent(mid - give))


def mid_close_limit(mid: float, give: float, width: float) -> float:
    """Debit limit: mid + give, rounded DOWN to the cent (toward the mid); never above
    the spread width (the user's $1.00 cap) nor below 0.01."""
    return min(round(width, 2), max(0.01, _floor_cent(mid + give)))


def takeable_debit(quotes: dict, short_occ: str, long_occ: str) -> float | None:
    """What closes the vertical at once: buy the short at its ask, sell the long at its
    bid. None when a quote is missing or invalid."""
    short, long = quotes.get(short_occ), quotes.get(long_occ)
    if not short or not long:
        return None
    values = [short.get("bid"), short.get("ask"), long.get("bid"), long.get("ask")]
    if any(v is None or not math.isfinite(float(v)) or float(v) < 0 for v in values):
        return None
    sb, sa, lb, la = map(float, values)
    if sa < sb or la < lb or sa <= 0:
        return None
    return max(0.0, sa - lb)


def last_resort_limit(takeable: float, width: float) -> float:
    """The 15:55 last resort (user decision 2026-12-08): the takeable debit, rounded up
    to the cent, never above the spread width (the $1.00 cap) nor below 0.01."""
    return min(round(width, 2), max(0.01, _ceil_cent(takeable)))
