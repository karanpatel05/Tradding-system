"""Historical replay of the XSP iron fly on REAL option trade prints.

Leg prices come from Tastytrade 1m/5m trade candles of the actual expired XSP 0DTE
contracts (``TradePrintFeed``), treated as the mid with a flat modeled bid/ask width.
Trades are not quotes: a print can sit at the bid or the ask, so the spread width is
run as a sensitivity. The replay drives the unmodified live ``IronFlyRunner`` (same
entry, stop, settlement, guards and persistence code) on a simulated clock.

No look-ahead: at clock time t inside a bar, a price is a point on that bar's path
O -> L -> H -> C (C >= O) or O -> H -> L -> C (C < O), reached in time order, so the
09:45:00 entry sees the 09:45 bar's open (its first print). Without a bar (no trade in
that interval) the last print is carried forward. Settlement is the close of the index
bar that ends at the session close; after-hours prints are never used.

Orders go through the production ``AlpacaFlyExecutor`` on a ``BacktestPort`` that fills
marketable orders at the replayed touch (there is no simulated executor in the app).
``ModelFeed`` (Black-Scholes on VIX1D) is kept only for the calibration check, which
showed it underprices real XSP 0DTE premiums; it is not used for results.
"""
from __future__ import annotations

import asyncio
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.options.blackscholes import bs_price
from app.strategies.iron_fly import calendar as cal
from app.strategies.iron_fly.feed import Contract, Quote, Spot

ET = ZoneInfo("America/New_York")
YEAR_SECONDS = 365 * 24 * 3600


@dataclass(frozen=True)
class QuoteModel:
    skew: float = 0.0          # vol points added per 1% the strike is BELOW spot (linear)
    spread_base: float = 0.03  # full bid/ask width = base + pct * mid, clamped
    spread_pct: float = 0.03
    spread_max: float = 0.20
    iv_floor: float = 0.05

    def iv(self, atm: float, spot: float, strike: float) -> float:
        moneyness_pct = (spot - strike) / spot * 100.0
        return max(self.iv_floor, atm + self.skew * moneyness_pct / 100.0)

    def width(self, mid: float) -> float:
        return min(self.spread_max, self.spread_base + self.spread_pct * mid)


class SimClock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def now(self) -> datetime:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t = self.t + timedelta(seconds=max(0.0, s))
        await asyncio.sleep(0)


class BarSeries:
    """Bars keyed by start time (ms) with a fixed width; regular hours only."""

    def __init__(self, bars: list[dict], minutes: int) -> None:
        import bisect  # noqa: F401  (used by last_close)
        self.ms = minutes * 60_000
        self.by_start: dict[int, dict] = {}
        for b in bars:
            t = datetime.fromtimestamp(b["time"] / 1000, ET)
            if time(9, 30) <= t.time() < time(16, 0):
                self.by_start[int(b["time"])] = b
        self.starts = sorted(self.by_start)

    def last_close(self, t: datetime) -> float | None:
        """Close of the latest bar that ENDED at or before t (carry-forward)."""
        import bisect
        ms = int(t.timestamp() * 1000)
        i = bisect.bisect_right(self.starts, ms - self.ms) - 1
        return None if i < 0 else self.by_start[self.starts[i]]["close"]

    def price_at(self, t: datetime) -> float | None:
        hit = self.bar_at(t)
        return path_price(*hit) if hit is not None else self.last_close(t)

    def bar_at(self, t: datetime) -> tuple[dict, float] | None:
        """(bar containing t, fraction of the bar elapsed), or None if missing."""
        ms = int(t.timestamp() * 1000)
        start = ms - ms % self.ms
        b = self.by_start.get(start)
        if b is None:
            return None
        return b, (ms - start) / self.ms

    def days(self) -> list[date]:
        return sorted({datetime.fromtimestamp(t / 1000, ET).date() for t in self.by_start})


def path_price(bar: dict, frac: float) -> float:
    """Price at fraction ``frac`` through the bar along O->L->H->C (up bar) or
    O->H->L->C (down bar), each leg a third of the bar."""
    o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
    pts = [o, l, h, c] if c >= o else [o, h, l, c]
    x = min(max(frac, 0.0), 1.0) * 3.0
    i = min(int(x), 2)
    return pts[i] + (pts[i + 1] - pts[i]) * (x - i)


class ModelFeed:
    """``Feed`` implementation over cached bars. Every quote is stamped at the clock's
    now (it is the current modeled NBBO), so freshness guards behave as live."""

    def __init__(self, clock, spot: BarSeries, vol: BarSeries, model: QuoteModel,
                 ticker: str = "XSP", strikes_each_side: int = 60) -> None:
        self.clock, self.spot_bars, self.vol_bars, self.model = clock, spot, vol, model
        self.ticker = ticker
        self.n = strikes_each_side
        self.meta: dict[str, tuple[str, float, date]] = {}
        self._last_vol: float | None = None

    def data_ready(self) -> bool:
        return True

    async def subscribe(self, symbols) -> None:
        return None

    def _spot(self, t: datetime) -> float | None:
        hit = self.spot_bars.bar_at(t)
        return None if hit is None else path_price(*hit)

    def _atm_iv(self, t: datetime) -> float | None:
        hit = self.vol_bars.bar_at(t)
        if hit is not None:
            self._last_vol = hit[0]["open"] / 100.0
        return self._last_vol

    async def contracts(self, ticker, expiry: date):
        s0 = self._spot(datetime.combine(expiry, time(9, 45), tzinfo=ET))
        if s0 is None:
            return []
        close = cal.close_time(expiry)
        out = []
        for k in range(round(s0) - self.n, round(s0) + self.n + 1):
            for r in ("C", "P"):
                sym = f".{ticker}{expiry:%y%m%d}{r}{k}"
                self.meta[sym] = (r, float(k), expiry)
                out.append(Contract(r, float(k), sym, f"{ticker} {expiry:%y%m%d}{r}{k:08d}",
                                    stops_trading_at=close))
        return out

    def spot(self, ticker):
        now = self.clock.now()
        s = self._spot(now)
        return None if s is None else Spot(s, now)

    def model_mid(self, right: str, strike: float, t: datetime, expiry: date) -> float | None:
        s, atm = self._spot(t), self._atm_iv(t)
        if s is None or atm is None:
            return None
        T = max((cal.close_time(expiry) - t).total_seconds(), 0.0) / YEAR_SECONDS
        return bs_price(s, strike, T, self.model.iv(atm, s, strike), 0.0, right)

    def quote(self, symbol):
        now = self.clock.now()
        r, k, exp = self.meta[symbol]
        m = self.model_mid(r, k, now, exp)
        if m is None:
            return None
        half = self.model.width(m) / 2.0
        return Quote(max(0.0, round(m - half, 2)), round(m + half, 2), now)

    async def settlement_price(self, ticker, d: date, close_dt: datetime, now: datetime):
        if now < close_dt:
            return None
        last = close_dt - timedelta(milliseconds=1)
        hit = self.spot_bars.bar_at(last)
        return None if hit is None else hit[0]["close"]


class TradePrintFeed:
    """``Feed`` over real option trade candles for one session. Quotes are the print
    path price +/- half a flat ``width``, stamped at the clock's now. Only the fetched
    contracts are listed, so the runner cannot pick an unfetched strike."""

    def __init__(self, clock, spot: BarSeries, day: dict, minutes: int, width: float,
                 ticker: str = "XSP") -> None:
        self.clock, self.spot_bars, self.width, self.ticker = clock, spot, width, ticker
        self.expiry = date.fromisoformat(day["date"])
        self.settle = day.get("settle")
        self.series: dict[str, BarSeries] = {}
        self.meta: dict[str, tuple[str, float]] = {}
        for sym, c in day["contracts"].items():
            self.series[sym] = BarSeries(c[f"{minutes}m"], minutes)
            self.meta[sym] = (c["right"], float(c["strike"]))

    def data_ready(self) -> bool:
        return True

    async def subscribe(self, symbols) -> None:
        return None

    async def contracts(self, ticker, expiry: date):
        if expiry != self.expiry:
            return []
        close = cal.close_time(expiry)
        return [Contract(r, k, sym, sym, stops_trading_at=close)
                for sym, (r, k) in self.meta.items()]

    def spot(self, ticker):
        now = self.clock.now()
        hit = self.spot_bars.bar_at(now)
        return None if hit is None else Spot(path_price(*hit), now)

    def quote(self, symbol):
        now = self.clock.now()
        series = self.series.get(symbol)
        p = series.price_at(now) if series else None
        if p is None:
            return None
        half = self.width / 2.0          # unrounded: cent rounding would add bias
        return Quote(max(0.0, p - half), p + half, now)

    async def settlement_price(self, ticker, d: date, close_dt: datetime, now: datetime):
        """The official close when the day file has it (SPX close / 10), else the close
        of the spot bar that ends at the session close."""
        if now < close_dt:
            return None
        if self.settle is not None:
            return self.settle
        hit = self.spot_bars.bar_at(close_dt - timedelta(milliseconds=1))
        return None if hit is None else hit[0]["close"]


# --------------------------------------------------------------------------- replay
class BacktestPort:
    """Alpaca stand-in for the replay, behind the REAL ``AlpacaFlyExecutor``: an order
    is marketable against the replayed print quotes (combo: limit credit <= natural =
    shorts at the bid, wings at the ask; single leg: limit through the touch) and then
    fills in full at the touch; otherwise it rests until the executor cancels it.
    Never used outside backtests (it can't place anything anywhere)."""

    def __init__(self, feed) -> None:
        self.feed = feed
        self.orders: dict[str, dict] = {}
        self._n = 0

    def _touch(self, sym: str):
        q = self.feed.quote(sym)
        return None if q is None else (q.bid, q.ask)

    async def submit(self, body: dict, intent: str, qty: int) -> dict:
        self._n += 1
        oid = f"bt{self._n}"
        self.orders[oid] = {"id": oid, "status": "new", "filled_qty": "0", "body": body,
                            "legs": []}
        return {"transmitted": True, "order_id": oid, "ref": oid}

    async def find_by_ref(self, ref):
        o = self.orders.get(ref)
        return ("found", o) if o else ("missing", None)

    def _try_fill(self, o: dict) -> None:
        b = o["body"]
        if b.get("order_class") == "mleg":
            t = {x["symbol"]: self._touch(x["symbol"]) for x in b["legs"]}
            if any(v is None for v in t.values()):
                return
            nat = (sum(t[x["symbol"]][0] for x in b["legs"] if x["side"] == "sell")
                   - sum(t[x["symbol"]][1] for x in b["legs"] if x["side"] == "buy"))
            if nat + 1e-9 < -float(b["limit_price"]):
                return
            o["legs"] = [{"symbol": x["symbol"], "side": x["side"], "filled_qty": b["qty"],
                          "filled_avg_price": str(t[x["symbol"]][0 if x["side"] == "sell"
                                                                 else 1])}
                         for x in b["legs"]]
        else:
            t = self._touch(b["symbol"])
            if t is None:
                return
            bid, ask = t
            lim = float(b["limit_price"])
            if (b["side"] == "buy" and lim + 1e-9 < ask) or (b["side"] == "sell"
                                                             and (bid <= 0 or lim > bid)):
                return
            o["filled_avg_price"] = str(ask if b["side"] == "buy" else bid)
        o["filled_qty"], o["status"] = b["qty"], "filled"

    async def get_order(self, oid: str):
        o = self.orders[oid]
        if o["status"] == "new":
            self._try_fill(o)
        return {k: v for k, v in o.items() if k != "body"}

    async def cancel(self, oid: str) -> None:
        o = self.orders[oid]
        if o["status"] == "new":
            o["status"] = "canceled"

    async def positions(self, *, include_expired: bool = False) -> dict[str, int]:
        net: dict[str, int] = {}
        for o in self.orders.values():
            b = o["body"]
            if b.get("order_class") == "mleg":
                for x in o["legs"]:
                    q = int(x["filled_qty"]) * (1 if x["side"] == "buy" else -1)
                    net[x["symbol"]] = net.get(x["symbol"], 0) + q
            elif int(o["filled_qty"]):
                q = int(o["filled_qty"]) * (1 if b["side"] == "buy" else -1)
                net[b["symbol"]] = net.get(b["symbol"], 0) + q
        return {k: v for k, v in net.items() if v}

    async def open_orders(self) -> list[dict]:
        return [{"id": o["id"], "symbol": o["body"].get("symbol"),
                 "legs": o["body"].get("legs") or []}
                for o in self.orders.values() if o["status"] == "new"]


async def replay(days: list[dict], spot: BarSeries, params, *, minutes: int,
                 width: float, key: str = "xsp_iron_fly",
                 capital: float = 5000.0) -> list[dict]:
    """Run the live runner over each session file (``days``: fetched leg data) with the
    production Alpaca executor on a ``BacktestPort``. The persisted daily-loss halt is
    cleared before every day (each day judged on its own); breaches are reported."""
    from dataclasses import replace as _replace

    from app.strategies.iron_fly import store
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor
    from app.strategies.iron_fly.runner import IronFlyRunner

    # No broker holds a resting stop in a replay, and the replay keeps the capped stop
    # close: broker stops and the market stop close are off whatever params arrive.
    params = _replace(params, mode="alpaca_paper", broker_stops=False,
                      stop_close_market=False)

    async def eq():
        return capital

    out = []
    for day in days:
        d = date.fromisoformat(day["date"])
        await store.clear_halt(key=key)
        clock = SimClock(datetime.combine(d, time(9, 0), tzinfo=ET))
        feed = TradePrintFeed(clock, spot, day, minutes, width)
        ex = AlpacaFlyExecutor(BacktestPort(feed), feed, clock, window=2.0, step=0.5,
                               cancel_wait=2.0, lookup_wait=1.0)
        runner = IronFlyRunner(key, params, feed, ex, clock, equity_fn=eq)
        s = await runner.run_session(d)
        if s is not None:
            row = summarize(s)
            row["data_gap"] = row["status"] == "skipped" and (
                "no valid quote" in row["reason"] or "no quote" in row["reason"])
            out.append(row)
    await store.clear_halt(key=key)
    return out


def summarize(s: dict) -> dict:
    legs = {l["role"]: l for l in s.get("legs") or []}
    stops = [r for r in ("short_call", "short_put")
             if legs.get(r, {}).get("exit_reason") == "stop"]
    entry_fills = [f for f in s.get("fills") or [] if f["kind"] == "entry"]
    slip = [f["slippage_vs_mid"] for f in entry_fills if f.get("slippage_vs_mid") is not None]
    return {
        "date": s["session_date"].isoformat(),
        "status": s["status"],
        "reason": s.get("reason") or "",
        "spot_at_entry": s.get("spot_at_entry"),
        "body": s.get("body_strike"),
        "contracts": s.get("contracts") or 0,
        "mid_credit": s.get("mid_credit"),
        "net_credit": s.get("net_credit"),
        "max_loss": s.get("max_loss"),
        "settlement": s.get("settlement_price"),
        "stops": stops,
        "stop_times": {r: legs[r].get("exit_time") for r in stops},
        "fees": s.get("fees") or 0.0,
        "pnl": s.get("realized_pnl"),
        "entry_slippage_per_leg": round(statistics.mean(slip), 4) if slip else None,
        "daily_loss_breached": bool(s.get("daily_loss_breached")),
    }


def aggregate(rows: list[dict]) -> dict:
    traded = [r for r in rows if r["status"] in ("settled", "closed") and r["pnl"] is not None]
    pnl = [r["pnl"] for r in traded]
    eq, peak, mdd = 0.0, 0.0, 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    return {
        "sessions": len(rows),
        "traded": len(traded),
        "rule_skips": {r["date"]: r["reason"] for r in rows
                       if r not in traded and not r.get("data_gap")},
        "data_gap_skips": {r["date"]: r["reason"] for r in rows if r.get("data_gap")},
        "total_pnl": round(sum(pnl), 2),
        "mean_pnl": round(statistics.mean(pnl), 2) if pnl else None,
        "median_pnl": round(statistics.median(pnl), 2) if pnl else None,
        "stdev_pnl": round(statistics.pstdev(pnl), 2) if len(pnl) > 1 else None,
        "best_day": round(max(pnl), 2) if pnl else None,
        "worst_day": round(min(pnl), 2) if pnl else None,
        "win_rate": round(len(wins) / len(pnl), 4) if pnl else None,
        "avg_win": round(statistics.mean(wins), 2) if wins else None,
        "avg_loss": round(statistics.mean(losses), 2) if losses else None,
        "max_drawdown": round(mdd, 2),
        "no_stop_days": sum(1 for r in traded if not r["stops"]),
        "one_stop_days": sum(1 for r in traded if len(r["stops"]) == 1),
        "two_stop_days": sum(1 for r in traded if len(r["stops"]) == 2),
        "fees": round(sum(r["fees"] for r in traded), 2),
        "avg_net_credit": round(statistics.mean(r["net_credit"] for r in traded), 4)
        if traded else None,
        "avg_entry_slippage_per_leg": round(statistics.mean(
            r["entry_slippage_per_leg"] for r in traded
            if r["entry_slippage_per_leg"] is not None), 4) if traded else None,
        "daily_loss_breaches": [r["date"] for r in rows if r["daily_loss_breached"]],
    }


def rmse(pairs: list[tuple[float, float]]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in pairs) / len(pairs)) if pairs else float("nan")
