"""The Backtests tab's strategy rules, one session at a time.

Research only: pure functions from market bars to dollars per 1 unit. They never place an
order or open a database. Each rule repeats the research backtest its history came from,
odd conventions included, so a new day is measured like the old ones.

A rule returns ``Result(pnl)``, or ``Result(None, reason)`` when it looked at the day and
its rules say not to trade. It raises ``Missing`` when market data is absent or unusable:
the day is then left out, never estimated.

A bar is ``{"t": ET datetime of the bar's start, "o", "h", "l", "c", "vw"}``. ``market``
offers ``spy()``, ``spy_close()``, ``qqq()``, ``xsp()``, ``spx()`` and
``options(symbols, start, end)`` for one day (see refresh_comparison_backtest.DayData)."""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)


class Missing(Exception):
    """The day can't be evaluated: market data is absent or can't be a real price."""


@dataclass(frozen=True)
class Result:
    pnl: float | None
    reason: str = ""
    note: str = ""          # how a price was found, when it wasn't the usual way


@dataclass(frozen=True)
class Session:
    """One trading day; ``close`` is 13:00 on a half day."""
    close: datetime

    @property
    def day(self):
        return self.close.date()

    @property
    def five_minute_bars(self) -> int:
        """How many 5-minute bars a full session has: 78, or 42 on a half day."""
        return int((self.close - self.at(9, 30)) / (5 * MINUTE))

    def at(self, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(self.day, time(hour, minute), ET)


def occ(root: str, day, right: str, strike: float) -> str:
    return f"{root}{day:%y%m%d}{right}{round(strike * 1000):08d}"


def _nearest(bars: list[dict], target: datetime, seconds: int) -> dict | None:
    """The bar starting nearest ``target``; the earlier one wins a tie."""
    near = [b for b in bars if abs((b["t"] - target).total_seconds()) <= seconds]
    return min(near, key=lambda b: abs((b["t"] - target).total_seconds()), default=None)


def _first_from(bars: list[dict], target: datetime, minutes: int = 10) -> dict | None:
    late = [b for b in bars if target <= b["t"] <= target + minutes * MINUTE]
    return min(late, key=lambda b: b["t"], default=None)


def _side(opened: float, closed: float) -> str | None:
    """A green first hour sells puts, a red one sells calls, a flat one trades nothing."""
    return "P" if closed > opened else "C" if closed < opened else None


def _payoff(side: str, spot: float, short: float, width: float) -> float:
    """What the spread costs at expiry, from 0 to its width."""
    return min(max(short - spot if side == "P" else spot - short, 0.0), width)


def _spread(session, market, root: str, side: str, reference: float, width: float,
            step: float, settle: float) -> Result:
    """A credit spread sold at 10:30 at the option bars' closes and held to expiry; the
    short strike is ``reference`` rounded away from the money."""
    away = math.floor if side == "P" else math.ceil
    short = away(reference / step) * step
    long = short - width if side == "P" else short + width
    symbols = [occ(root, session.day, side, k) for k in (short, long)]
    entry = session.at(10, 30)
    bars = market.options(symbols, entry - 2 * MINUTE, entry + 2 * MINUTE)
    sold, bought = (_nearest(bars.get(s, []), entry, 90) for s in symbols)
    if sold is None or bought is None:
        raise Missing("no option price at 10:30")
    credit = round(sold["c"] - bought["c"], 2)
    if 0 <= credit < 0.01:
        return Result(None, "no credit to collect")
    if credit < 0 or credit >= width:
        raise Missing("the 10:30 option prices don't fit together")
    return Result(round((credit - round(_payoff(side, settle, short, width), 2)) * 100, 2))


# --- QQQ: first-hour direction, 10:30 entry ---------------------------------------------

def qqq_spread(width: float, range_edge: bool):
    def rule(session: Session, market) -> Result:
        bars = market.qqq()
        hour = [b for b in bars if session.at(9, 30) <= b["t"] < session.at(10, 30)]
        opening = [b for b in hour if b["t"] < session.at(9, 35)]
        closing = [b for b in hour if b["t"] > session.at(10, 24)]
        if not opening or not closing:
            raise Missing("part of the first hour's prices is missing")
        # The research settles on the last bar starting at or before the close, which is
        # the closing minute itself. Early closes settle at 13:00 (the user, 2026-12-26).
        last = [b for b in bars if session.at(9, 30) <= b["t"] <= session.close]
        if last[-1]["t"] < session.close - 5 * MINUTE:
            raise Missing("no price at the close")
        side = _side(opening[0]["o"], closing[-1]["c"])
        if side is None:
            return Result(None, "flat first hour")
        reference = closing[-1]["c"]
        if range_edge:
            reference = min(b["l"] for b in hour) if side == "P" else max(b["h"] for b in hour)
        result = _spread(session, market, "QQQ", side, reference, width, 1.0, last[-1]["c"])
        early = last[-1]["t"] < session.close - MINUTE
        return replace(result, note=f"settled on the {last[-1]['t']:%H:%M} price") if early else result
    return rule


# --- XSP and SPX: the same idea on 5-minute index bars, cash settled --------------------

def _index_day(session: Session, bars: list[dict]) -> tuple[float, float, float]:
    """(first-hour open, first-hour close, settlement) from 5-minute bars."""
    if not bars:
        raise Missing("no index prices for the day")
    by_time = {b["t"]: b for b in bars}
    first, last = by_time.get(session.at(9, 30)), by_time.get(session.at(10, 25))
    if first is None or last is None:
        raise Missing("part of the first hour's prices is missing")
    end = by_time.get(session.close - 5 * MINUTE)
    if end is None:
        raise Missing("no price at the close")
    return first["o"], last["c"], end["c"]


def index_spread(underlying: str, width: float):
    root, step = {"XSP": ("XSP", 1.0), "SPX": ("SPXW", 5.0)}[underlying]

    def rule(session: Session, market) -> Result:
        opened, closed, settle = _index_day(session, getattr(market, underlying.lower())())
        side = _side(opened, closed)
        if side is None:
            return Result(None, "flat first hour")
        return _spread(session, market, root, side, closed, width, step, settle)
    return rule


class _WithXsp:
    """The same market with other XSP bars."""

    def __init__(self, market, bars: list[dict]):
        self._market, self._bars = market, bars

    def xsp(self) -> list[dict]:
        return self._bars

    def __getattr__(self, name):
        return getattr(self._market, name)


def one_bar_from_spx(rule):
    """When exactly one XSP bar of the day is missing, take it from SPX / 10, which is how
    XSP is defined (the PM, 2026-12-26). Only when it can't matter: the result must be the
    same with that bar moved either way by 0.2 points, or by the largest gap between XSP
    and SPX / 10 on the day's other bars if that is more. Otherwise the day stays out."""
    def filled(session: Session, market) -> Result:
        try:
            return rule(session, market)
        except Missing:
            xsp, spx = ({b["t"]: b for b in bars if session.at(9, 30) <= b["t"] < session.close}
                        for bars in (market.xsp(), market.spx()))
            count = session.five_minute_bars
            gone = [t for t in (session.at(9, 30) + 5 * i * MINUTE for i in range(count)) if t not in xsp]
            if len(gone) != 1 or len(spx) != count:
                raise
            t = gone[0]
            margin = max(0.2, *(abs(b[k] - spx[at][k] / 10) for at, b in xsp.items() for k in "oc"))
            results = []
            for move in (0.0, -margin, margin):
                bar = {"t": t, **{k: round(spx[t][k] / 10, 2) + move for k in "ohlc"}}
                try:
                    results.append(rule(session, _WithXsp(market, sorted([*xsp.values(), bar], key=lambda b: b["t"]))))
                except Missing:
                    if not move:
                        raise               # something else is missing too
                    results.append(None)
            if any(r != results[0] for r in results):
                raise Missing(f"the {t:%H:%M} XSP price is missing, and the result depends on it") from None
            what = "open" if t == session.at(9, 30) else "price"
            return replace(results[0], note=f"{t:%H:%M} {what} from SPX/10")
    return filled


def spx_ten_wide(session: Session, market) -> Result:
    """The earlier SPX project: the nearest $5 strike, sold at the 10:30 bar's open."""
    bars = market.spx()
    opened, closed, settle = _index_day(session, bars)
    if len([b for b in bars if session.at(9, 30) <= b["t"] < session.at(10, 30)]) != 12:
        raise Missing("part of the first hour's prices is missing")
    side = _side(opened, closed)
    if side is None:
        return Result(None, "flat first hour")
    short = float((Decimal(str(closed)) / 5).quantize(Decimal(1), ROUND_HALF_UP) * 5)
    symbols = [occ("SPXW", session.day, side, k) for k in (short, short - 10 if side == "P" else short + 10)]
    entry = session.at(10, 30)
    got = market.options(symbols, entry, entry + MINUTE)
    prices = [next((b["o"] for b in got.get(s, []) if b["t"] == entry and b["o"] > 0), None) for s in symbols]
    if None in prices:
        raise Missing("no option price at 10:30")
    credit = prices[0] - prices[1]
    if not 0.01 <= credit < 10:
        raise Missing("the 10:30 option prices don't fit together")
    return Result(round((credit - _payoff(side, settle, short, 10)) * 100, 2))


def spx_put_10am(session: Session, market) -> Result:
    """An at-the-money 10-wide put spread at 10:00, closed at 25% of the credit."""
    spots = {b["t"]: b["c"] for b in market.spx()}
    spot = spots.get(session.at(9, 55))
    if spot is None:
        raise Missing("no SPX price at 10:00")
    short = math.floor(spot / 5 + 0.5) * 5
    symbols = [occ("SPXW", session.day, "P", k) for k in (short, short - 10)]
    entry = session.at(10)
    got = market.options(symbols, entry, session.close)
    sold, bought = ({b["t"]: b["c"] for b in got.get(s, []) if b["c"] > 0} for s in symbols)
    values = [(t, sold[t] - bought[t]) for t in sorted(sold.keys() & bought.keys())
              if entry <= t < session.close]
    opened = next(((t, v) for t, v in values if t < entry + 3 * MINUTE and 0 < v < 10), None)
    if opened is None:
        raise Missing("no option price at 10:00")
    start, credit = opened
    for t, value in values:
        if t > start and 0 <= value <= 10 and value <= credit * 0.75:
            return Result(round((credit - value) * 100, 2))
    settle = spots.get(session.close - 5 * MINUTE)
    if settle is None:
        raise Missing("no price at the close")
    return Result(round((credit - _payoff("P", settle, short, 10)) * 100, 2))


# --- SPY: the short straddle ------------------------------------------------------------

def spy_straddle(session: Session, market) -> Result:
    """Sold at 9:45; each leg is bought back at 1.5x its entry, else held to expiry."""
    entry, half_spread, fee = session.at(9, 45), 0.02, 0.035
    bar = _first_from(market.spy(), entry)
    if bar is None:
        raise Missing("no SPY price at 9:45")
    strike, closed = round(bar["vw"]), round(market.spy_close(), 4)
    symbols = {right: occ("SPY", session.day, right, strike) for right in "CP"}
    got = market.options(list(symbols.values()), entry, session.close + 2 * MINUTE)
    total = fees = 0.0
    for right, symbol in symbols.items():
        bars = sorted(got.get(symbol, []), key=lambda b: b["t"])
        first = _first_from(bars, entry)
        if first is None or first["vw"] <= 0:
            raise Missing("no option price at 9:45")
        stop = 1.5 * first["vw"]
        hit = next((b for b in bars if entry < b["t"] <= session.close + MINUTE and b["h"] >= stop), None)
        if hit is not None:
            cost, legs = round(max(stop, hit["o"]), 4) + half_spread, 2
        else:
            cost = round(max(0.0, closed - strike if right == "C" else strike - closed), 4)
            legs = 2 if cost > 0 else 1
        total += (round(first["vw"], 4) - half_spread - cost) * 100
        fees += legs * fee
    return Result(round(total - fees, 2))


# Every strategy this job works out itself. xsp_ironfly comes from the XSP job's own file.
RULES = {
    "spy_straddle": spy_straddle,
    "qqq_1w": qqq_spread(1, False),
    "qqq_2w": qqq_spread(2, False),
    "qqq_re_1w": qqq_spread(1, True),
    "qqq_re_2w": qqq_spread(2, True),
    "xsp_1w": one_bar_from_spx(index_spread("XSP", 1)),
    "xsp_2w": one_bar_from_spx(index_spread("XSP", 2)),
    "spx_5w": index_spread("SPX", 5),
    "spx_10w": spx_ten_wide,
    "spx_put_10am": spx_put_10am,
}
