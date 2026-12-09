"""The home-page market overview shows the XSP cash index (the iron fly's underlying),
quoted from its last value: an index has no bid/ask, so it never waits for a Quote."""
import pytest

from app.marketdata import facade
from app.services import market


@pytest.mark.asyncio
async def test_xsp_row_is_featured_and_quoted_as_an_index(monkeypatch):
    seen = {}

    async def stock_quotes(symbols, timeout=2.5):
        seen["stock"] = list(symbols)
        return {s: {"bid": 1.0, "ask": 1.2, "last": 1.1, "close": 1.0, "price": 1.1}
                for s in symbols}

    async def index_quote(symbol):
        seen.setdefault("index", []).append(symbol)
        return {"bid": None, "ask": None, "last": 741.25, "close": 738.0, "price": 741.25}

    async def weekly(symbols):
        return {"XSP": 0.012}

    monkeypatch.setattr(market, "facade_stock_quotes", stock_quotes)
    monkeypatch.setattr(market, "facade_index_quote", index_quote)
    monkeypatch.setattr(market, "_weekly_changes", weekly)
    out = await market.get_market_overview()
    xsp = next(ix for ix in out["indices"] if ix["symbol"] == "XSP")
    assert xsp["name"] == "Mini-SPX" and xsp["kind"] == "index" and xsp["featured"] is True
    assert (xsp["last"], xsp["prev_close"]) == (741.25, 738.0)
    assert xsp["change"] == 3.25 and xsp["change_pct"] == round(3.25 / 738.0, 4)
    assert xsp["week_change_pct"] == 0.012
    assert "XSP" not in seen["stock"] and seen["index"] == ["XSP"]
    assert {"SPY", "QQQ", "DIA", "IWM", "VIXY"} <= set(seen["stock"])
    # same row shape as the ETF rows
    spy = next(ix for ix in out["indices"] if ix["symbol"] == "SPY")
    assert set(xsp) == set(spy)


@pytest.mark.asyncio
async def test_no_xsp_value_gives_a_null_row_not_an_error(monkeypatch):
    async def stock_quotes(symbols, timeout=2.5):
        return {s: {"bid": 1.0, "ask": 1.2, "last": 1.1, "close": 1.0, "price": 1.1}
                for s in symbols}

    async def index_quote(symbol):
        return None

    async def weekly(symbols):
        return {}
    monkeypatch.setattr(market, "facade_stock_quotes", stock_quotes)
    monkeypatch.setattr(market, "facade_index_quote", index_quote)
    monkeypatch.setattr(market, "_weekly_changes", weekly)
    out = await market.get_market_overview()
    xsp = next(ix for ix in out["indices"] if ix["symbol"] == "XSP")
    assert xsp["last"] is None and out["data_available"] is True


class _FakeStreamer:
    def __init__(self, last, prev):
        self.last, self.prev = last, prev
        self.quote_calls = 0

    async def quote(self, symbol, timeout=3.0):
        self.quote_calls += 1
        raise AssertionError("an index has no Quote; never wait for one")

    async def trade_price(self, symbol, timeout=3.0):
        self.trade_timeout = timeout
        return self.last

    def prev_close(self, symbol):
        return self.prev


@pytest.mark.asyncio
async def test_index_quote_reads_only_the_trade(monkeypatch):
    fake = _FakeStreamer(741.25, 738.0)
    monkeypatch.setattr(facade, "_get_streamer", lambda: fake)
    q = await facade.index_quote("XSP")
    assert q == {"bid": None, "ask": None, "last": 741.25, "close": 738.0, "price": 741.25}
    assert fake.quote_calls == 0 and fake.trade_timeout == 2.5      # same budget as ETFs
    monkeypatch.setattr(facade, "_get_streamer", lambda: _FakeStreamer(None, None))
    assert await facade.index_quote("XSP") is None



@pytest.mark.asyncio
async def test_the_streamed_overview_never_waits_for_an_index_quote(monkeypatch):
    from app.services import market_stream as ms
    fake = _FakeStreamer(741.25, 738.0)
    calls = []

    async def quote(symbol, timeout=3.0):
        calls.append(("quote", symbol))
        if symbol == "XSP":
            raise AssertionError("never wait for an index Quote")

    async def trade_price(symbol, timeout=3.0):
        calls.append(("trade", symbol))
        return 1.0
    fake.quote, fake.trade_price = quote, trade_price
    monkeypatch.setattr(ms, "_streamer", lambda: fake)
    await ms.MarketStream()._subscribe_all()
    assert ("trade", "XSP") in calls and ("quote", "XSP") not in calls
    assert ("quote", "SPY") in calls and ("trade", "SPY") in calls
