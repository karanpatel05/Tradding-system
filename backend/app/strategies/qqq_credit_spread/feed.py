"""Tastytrade market data for the QQQ spread (data only; no orders ever go there).

* option quotes: the day's QQQ chain maps each unpadded OCC symbol to its DXLink
  streamer symbol; bid/ask come from the shared streamer cache with their receive time,
  so a stale quote is never used to price an order. Legs are read in parallel, and at
  10:29 ``prime`` loads the chain and subscribes the candidate strikes on both sides;
* minute bars: the shared candle collector (``marketdata.facade.bars``), the same
  Tastytrade candles the external runner reads.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import date, datetime

logger = logging.getLogger("trading.qqq_spread.feed")

CHAIN_TIMEOUT = 15.0
MAX_QUOTE_AGE = 30.0     # seconds; older is no quote
QUOTE_WAIT = 3.0         # seconds to wait for a leg's first (or a fresher) quote
PRIME_REACH = 3.0        # dollars either side of spot whose strikes are primed at 10:29


class TastytradeSpreadFeed:
    def __init__(self, ticker: str = "QQQ") -> None:
        self.ticker = ticker
        self._streamer_syms: dict[date, dict[str, str]] = {}

    def _streamer(self):
        from app.tastytrade.streamer import get_streamer
        return get_streamer()

    async def _symbol_map(self, expiry: date) -> dict[str, str]:
        hit = self._streamer_syms.get(expiry)
        if hit:
            return hit
        from tastytrade.instruments import get_option_chain

        from app.tastytrade.session import get_tt_session
        sess = await get_tt_session()
        if sess is None:
            return {}
        try:
            chain = await asyncio.wait_for(get_option_chain(sess, self.ticker), CHAIN_TIMEOUT)
        except Exception:  # noqa: BLE001 - retryable
            logger.warning("QQQ chain lookup failed", exc_info=True)
            return {}
        out = {}
        for o in chain.get(expiry, []):
            if o.streamer_symbol and o.symbol:
                out[str(o.symbol).replace(" ", "")] = o.streamer_symbol
        if out:
            self._streamer_syms = {expiry: out}
        return out

    async def _one_quote(self, st, occ: str, sym: str, max_age: float) -> dict | None:
        """One leg's {bid, ask, mid}, or None. A subscription already open (primed at
        10:29) answers from the cache at once; if that cached quote is older than
        ``max_age`` it waits up to QUOTE_WAIT for a fresher update rather than drop the
        leg - the same patience a first subscription gets."""
        try:
            await st.quote(sym, timeout=QUOTE_WAIT)        # subscribes on first use
        except Exception:  # noqa: BLE001
            logger.warning("quote %s failed", sym, exc_info=True)
            return None
        q, ts = st.cached_quote(sym)
        waited = 0.0
        while (not q or ts is None or time.time() - ts > max_age) and waited < QUOTE_WAIT:
            await asyncio.sleep(0.1)
            waited += 0.1
            q, ts = st.cached_quote(sym)
        if not q or ts is None or time.time() - ts > max_age:
            return None
        bid, ask = q.get("bid"), q.get("ask")
        if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid:
            return None
        return {"bid": float(bid), "ask": float(ask),
                "mid": round((float(bid) + float(ask)) / 2, 4),
                # displayed top-of-book size (logged, never used to decide)
                "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size")}

    async def option_quotes(self, occs: list[str], expiry: date,
                            max_age: float = MAX_QUOTE_AGE) -> dict[str, dict]:
        """{occ: {bid, ask, mid}} for every symbol with a fresh, valid quote. The legs
        are read at the same time, not one after the other."""
        smap = await self._symbol_map(expiry)
        st = self._streamer()
        pairs = [(occ, smap[occ]) for occ in occs if smap.get(occ)]
        quotes = await asyncio.gather(*(self._one_quote(st, occ, sym, max_age)
                                        for occ, sym in pairs))
        return {occ: q for (occ, _), q in zip(pairs, quotes) if q is not None}

    async def prime(self, expiry: date, spot: float, reach: float = PRIME_REACH) -> int:
        """Before 10:30: load the expiry's chain and symbol map and subscribe to quotes
        on every strike the 10:30 signal could pick if QQQ ends the hour within
        ``reach`` dollars of ``spot``, on BOTH sides, so the decision reads them from
        the cache. Returns how many have a fresh quote. Best effort: any failure just
        leaves today's path (load and subscribe at 10:30) to do it."""
        from app.strategies.qqq_credit_spread import logic as L
        smap = await self._symbol_map(expiry)
        if not smap:
            return 0
        inc = L.INCREMENT
        lo, hi = spot - reach, spot + reach
        # A put spread sells floor(close) and buys one below; a call spread sells
        # ceil(close) and buys one above (logic.first_hour_signal).
        puts = range(int(math.floor(lo / inc)) - 1, int(math.floor(hi / inc)) + 1)
        calls = range(int(math.ceil(lo / inc)), int(math.ceil(hi / inc)) + 2)
        occs = ([L.occ_symbol(expiry, "P", k * inc, self.ticker) for k in puts]
                + [L.occ_symbol(expiry, "C", k * inc, self.ticker) for k in calls])
        quotes = await self.option_quotes(occs, expiry)
        return len(quotes)

    async def spot(self, max_age: float = 60.0) -> float | None:
        """Latest QQQ price (last trade, else the quote mid), or None when nothing fresh
        within ``max_age`` seconds. Used by the pin-risk check near the close."""
        st = self._streamer()
        try:
            await st.trade_price(self.ticker, timeout=3.0)      # subscribes on first use
        except Exception:  # noqa: BLE001 - a missing price is reported as None
            logger.warning("QQQ spot read failed", exc_info=True)
        price, ts = st.cached_trade(self.ticker)
        if price and price > 0 and ts is not None and time.time() - ts <= max_age:
            return float(price)
        q, qts = st.cached_quote(self.ticker)
        if q and qts is not None and time.time() - qts <= max_age:
            bid, ask = q.get("bid"), q.get("ask")
            if bid and ask and 0 < bid <= ask:
                return round((float(bid) + float(ask)) / 2, 4)
        return None

    async def minute_bars(self, start: datetime, end: datetime) -> list[dict]:
        """The strategy's own bars: the first hour's before its entry, and the last one's after the
        close. No order of either QQQ strategy is working then, so for these the price connection
        may be replaced when its candle channel is dead. (XSP's could be: to settle before XSP is
        switched on.)"""
        from app.marketdata.facade import bars
        return await bars(self.ticker, "1m", start=start, end=end, replaces=True)
