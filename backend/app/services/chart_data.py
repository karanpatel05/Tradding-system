"""Chart data for the Chart screen: candle history and watchlist quotes.

Intraday previews read the local archive. Full history comes from Tastytrade's
shared candle collector and is cached briefly per symbol and interval.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, time as daytime, timedelta, timezone

from app.marketdata.facade import (bars as facade_bars, index_quote as facade_index_quote,
                                    stock_quotes as facade_stock_quotes)
from app.services import minute_store
from app.services.market import ET, REGULAR_OPEN, get_market_status, regular_session_close

logger = logging.getLogger("trading.chart_data")

# Intervals the candle feed supports, with how much history each one loads.
BAR_LOOKBACK_DAYS = {"1m": 3, "5m": 10, "15m": 30, "1d": 400}
PREVIEW_INTERVAL_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}
PREVIEW_MAX_BARS = 160
PREVIEW_LOOKBACK_DAYS = 8
# Live strategies fetch their bars through the same one-at-a-time candle collector,
# so chart requests are cached long enough that several panes and tabs share one fetch.
BARS_TTL_SECONDS = 45.0
RECOVERY_TTL_SECONDS = 2.0
MAX_QUOTE_SYMBOLS = 20

_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
_bars_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_bars_locks: dict[tuple[str, str], asyncio.Lock] = {}


class ChartDataError(ValueError):
    """Invalid chart-data request (bad symbol or interval)."""


def normalize_symbol(raw: str) -> str:
    symbol = (raw or "").strip().upper()
    if not _SYMBOL.match(symbol):
        raise ChartDataError(f"Invalid symbol: {raw!r}")
    return symbol


def _ms(local: datetime) -> int:
    return int(local.timestamp() * 1000)


def _regular_bounds(day: date) -> tuple[int | None, int | None]:
    close = regular_session_close(day)
    if close is None:
        return None, None
    return _ms(datetime.combine(day, REGULAR_OPEN, ET)), _ms(close)


async def saved_minutes(symbol: str, day: date | None = None) -> dict:
    """One archived New York date, including extended hours. Reads never subscribe."""
    symbol = normalize_symbol(symbol)
    if day is None:
        latest = await minute_store.latest_minute(symbol)
        if latest is not None:
            day = datetime.fromtimestamp(latest / 1000, ET).date()
    result = {"symbol": symbol, "day": day.isoformat() if day else None, "interval": "1m",
              "source": "archive", "bars": [], "regular_open_ms": None, "regular_close_ms": None}
    if day is None:
        return result
    if day == date.max:
        raise ChartDataError("Session date is out of range")
    start = datetime.combine(day, daytime.min, ET)
    result["bars"] = await minute_store.read_minutes(symbol, _ms(start), _ms(start + timedelta(days=1)))
    result["regular_open_ms"], result["regular_close_ms"] = _regular_bounds(day)
    return result


async def _saved_regular_bars(symbol: str) -> list[dict]:
    latest = await minute_store.latest_minute(symbol)
    if latest is None:
        return []
    last_day = datetime.fromtimestamp(latest / 1000, ET).date()
    # Look behind a weekend, holiday or pre-market-only session when the feed is down.
    first_day = last_day - timedelta(days=7)
    start = datetime.combine(first_day, daytime.min, ET)
    rows = await minute_store.read_minutes(symbol, _ms(start), latest + 1)
    windows = [_regular_bounds(first_day + timedelta(days=i)) for i in range(8)]
    return [bar for bar in rows if any(lo is not None and lo <= bar["time"] < hi for lo, hi in windows)]


def _session_candles(minutes: list[dict], session_open: int, width_minutes: int) -> list[dict]:
    if width_minutes == 1:
        return minutes
    width_ms = width_minutes * 60_000
    candles = []
    for minute in minutes:
        bucket = session_open + (minute["time"] - session_open) // width_ms * width_ms
        if not candles or candles[-1]["time"] != bucket:
            candles.append({**minute, "time": bucket})
            continue
        candle = candles[-1]
        candle["high"] = max(candle["high"], minute["high"])
        candle["low"] = min(candle["low"], minute["low"])
        candle["close"] = minute["close"]
        candle["volume"] += minute["volume"]
    return candles


async def preview_bars(symbol: str, interval: str) -> dict:
    """Recent regular-session archive candles for the first chart render."""
    symbol = normalize_symbol(symbol)
    if interval not in PREVIEW_INTERVAL_MINUTES:
        raise ChartDataError(f"Unsupported preview interval: {interval!r}")
    bars = []
    latest = await minute_store.latest_minute(symbol)
    if latest is not None:
        last_day = datetime.fromtimestamp(latest / 1000, ET).date()
        for offset in range(PREVIEW_LOOKBACK_DAYS):
            start, end = _regular_bounds(last_day - timedelta(days=offset))
            if start is None or start > latest:
                continue
            minutes = await minute_store.read_minutes(symbol, start, min(end, latest + 1))
            candles = _session_candles(minutes, start, PREVIEW_INTERVAL_MINUTES[interval])
            remaining = PREVIEW_MAX_BARS - len(bars)
            bars = candles[-remaining:] + bars
            if len(bars) == PREVIEW_MAX_BARS:
                break
    return {"symbol": symbol, "interval": interval, "bars": bars,
            "source": "archive" if bars else None,
            "note": "Showing saved regular-session candles." if bars else "No saved regular-session candles."}


def _clean_bar(bar: dict) -> dict | None:
    try:
        out = {
            "time": int(bar["time"]),
            "open": float(bar["open"]),
            "high": float(bar["high"]),
            "low": float(bar["low"]),
            "close": float(bar["close"]),
            "volume": float(bar.get("volume") or 0.0),
        }
    except (KeyError, TypeError, ValueError):
        return None
    if min(out["open"], out["high"], out["low"], out["close"]) <= 0:
        return None
    return out


async def get_bars(symbol: str, interval: str, now: float | None = None,
                   *, recover: bool = False) -> dict:
    """Candle history for one symbol, oldest first. Never raises for feed problems."""
    symbol = normalize_symbol(symbol)
    if interval not in BAR_LOOKBACK_DAYS:
        raise ChartDataError(f"Unsupported interval: {interval!r}")
    key = (symbol, interval)
    clock = time.monotonic if now is None else (lambda: now)
    # Refill a gap promptly. Tabs recovering together can share the same fetch.
    ttl = RECOVERY_TTL_SECONDS if recover else BARS_TTL_SECONDS

    cached = _bars_cache.get(key)
    if cached and clock() - cached[0] < ttl:
        return cached[1]

    lock = _bars_locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _bars_cache.get(key)  # another request may have filled it meanwhile
        if cached and clock() - cached[0] < ttl:
            return cached[1]
        start = datetime.now(timezone.utc) - timedelta(days=BAR_LOOKBACK_DAYS[interval])
        result = {"symbol": symbol, "interval": interval, "bars": [], "source": None, "note": None}
        try:
            raw = await facade_bars(symbol, interval, start)
        except Exception as exc:  # noqa: BLE001 - feed problems degrade, never 500
            logger.warning("Bar fetch failed for %s %s: %s", symbol, interval, exc)
            result["note"] = "Market data feed temporarily unavailable."
            raw = []
        bars = [b for b in (_clean_bar(x) for x in raw or []) if b]
        bars.sort(key=lambda b: b["time"])
        result["bars"] = bars
        if not bars:
            if interval == "1m":
                try:
                    saved = await _saved_regular_bars(symbol)
                except Exception as exc:  # noqa: BLE001 - archive failure should not disable chart fallback
                    logger.warning("Saved minutes unavailable for %s: %s", symbol, exc)
                    saved = []
                if saved:
                    result.update(bars=saved, source="archive", note="Showing saved regular-session minutes.")
                    return result
            # Not cached: an empty answer usually means the feed is still (re)connecting,
            # and caching it would pin every chart pane to sample data for the TTL.
            result["note"] = result["note"] or "No candle data returned (feed not connected or market closed)."
            return result
        result["source"] = "tastytrade"
        _bars_cache[key] = (clock(), result)
        return result


def parse_symbols(raw_symbols: str) -> list[str]:
    """Validate and deduplicate the symbols in a market-data request."""
    symbols: list[str] = []
    for part in (raw_symbols or "").split(","):
        if part.strip():
            s = normalize_symbol(part)
            if s not in symbols:
                symbols.append(s)
    if not symbols:
        raise ChartDataError("No symbols given")
    if len(symbols) > MAX_QUOTE_SYMBOLS:
        raise ChartDataError(f"At most {MAX_QUOTE_SYMBOLS} symbols")
    return symbols


async def get_quotes(raw_symbols: str) -> dict:
    """Last price and change from previous close for a short watchlist."""
    symbols = parse_symbols(raw_symbols)
    from app.services.market import CASH_INDICES
    stocks = [s for s in symbols if s not in CASH_INDICES]
    cash = [s for s in symbols if s in CASH_INDICES]
    quotes: dict[str, dict] = {}
    try:
        quotes.update(await facade_stock_quotes(stocks, timeout=2.5) if stocks else {})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watchlist quote fetch failed: %s", exc)
    # A cash index (SPX, XSP) has no bid/ask Quote: read its last value, never wait for one.
    for sym, q in zip(cash, await asyncio.gather(*(facade_index_quote(c) for c in cash),
                                                 return_exceptions=True)):
        if isinstance(q, BaseException):
            logger.warning("Index quote fetch failed for %s: %s", sym, q)
            continue
        if q:
            quotes[sym] = q
    out: dict[str, dict] = {}
    for s in symbols:
        q = quotes.get(s) or {}
        price, close = q.get("price"), q.get("close")
        change = (price / close - 1) * 100 if price and close else None
        out[s] = {"price": price, "close": close, "bid": q.get("bid"), "ask": q.get("ask"),
                  "change_pct": change}
    available = any(v["price"] is not None for v in out.values())
    # The chart folds these prices into its newest candle only in the regular session; the
    # server's session knows NYSE holidays, so the browser never opens candles on a closed day.
    return {"quotes": out, "data_available": available, "session": get_market_status()["session"],
            "note": None if available else "No quote data (feed not connected or market closed)."}
