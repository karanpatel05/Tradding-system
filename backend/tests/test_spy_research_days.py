"""Offline parity checks for incremental expiry-valued SPY Research sessions."""
from datetime import datetime, time

import httpx
import pytest

from scripts.spy_research_days import ET, price_fly, price_session


SESSION = {"date": "2026-11-27", "open": "09:30", "close": "13:00"}
CALL, PUT = "SPY261127C00500000", "SPY261127P00500000"
CALL_WING, PUT_WING = "SPY261127C00510000", "SPY261127P00490000"


def bar(hhmm, vwap):
    timestamp = datetime.combine(datetime.fromisoformat(SESSION["date"]).date(), time.fromisoformat(hhmm), ET)
    return {"t": timestamp.isoformat(), "vw": vwap, "o": vwap, "h": vwap, "c": vwap}


def query(*, stock_close=True, missing_entry=False, partial_options=False, empty_options=False):
    def respond(request):
        assert request.method == "GET" and request.url.host == "data.alpaca.markets"
        params = request.url.params
        assert params["end"].endswith("13:01:00-05:00")
        if request.url.path == "/v2/stocks/bars":
            stock = [bar("09:45", 499.5)]
            if stock_close:
                stock.append(bar("12:59", 505))
            if params["timeframe"] == "1Day":
                stock = [bar("00:00", 505)]
            return httpx.Response(200, json={"bars": {"SPY": stock}})
        assert request.url.path == "/v1beta1/options/bars"
        if empty_options:
            return httpx.Response(200, json={"bars": {}})
        if params["start"].endswith("12:55:00-05:00"):
            return httpx.Response(200, json={"bars": {}})
        assert set(params["symbols"].split(",")) == {CALL, PUT, CALL_WING, PUT_WING}
        if "page_token" not in params:
            body = [bar("10:45" if missing_entry else "09:45", 1.0),
                    dict(bar("11:00", 1.6), h=1.8, o=1.7)]
            return httpx.Response(200, json={"bars": {CALL: body}, "next_page_token": "more"})
        assert params["page_token"] == "more"
        puts = [bar("09:45", 1.5)]
        if not partial_options:
            puts.append(bar("12:59", 0.01))
        return httpx.Response(200, json={"bars": {PUT: puts, CALL_WING: [bar("09:47", .20)],
                                                   PUT_WING: [bar("09:45", .10)]}})
    return httpx.Client(base_url="https://data.alpaca.markets", transport=httpx.MockTransport(respond))


def test_half_day_stop_on_gap_through_and_execution_fees():
    with query() as client:
        amounts, reason = price_session(client, SESSION)
    assert reason is None
    assert {k: amounts[k] for k in ("gross_pnl_usd", "commissions_usd", "fees_usd", "net_pnl_usd")} == {
        "gross_pnl_usd": "50.000000", "commissions_usd": "0.00", "fees_usd": "0.24", "net_pnl_usd": "49.760000"}   # + TAF $0.01
    # The legs behind that P&L: body 500 (499.5 rounds up), $10 wings, the call
    # stopped at its 1.70 gap-through open, everything else expired at intrinsic.
    assert {k: v for k, v in amounts.items() if k not in ("gross_pnl_usd", "commissions_usd", "fees_usd",
                                                          "net_pnl_usd")} == {
        "spot_entry": "499.5000", "spot_close": "505.0000", "body_strike": "500",
        "call_wing_strike": "510", "put_wing_strike": "490",
        "short_call_entry": "1.0000", "short_put_entry": "1.5000",
        "long_call_entry": "0.2000", "long_put_entry": "0.1000",
        "long_call_source": "market", "long_put_source": "market",
        "short_call_exit": "1.7000", "short_put_exit": "0.0000",
        "long_call_exit": "0.0000", "long_put_exit": "0.0000",
        "short_call_exit_method": "stop", "short_put_exit_method": "expiry"}


def test_entry_unavailable_after_a_complete_options_day():
    with query(missing_entry=True) as client:
        assert price_session(client, SESSION) == (None, "no_option_entry")


@pytest.mark.parametrize("kwargs", [{"stock_close": False}, {"partial_options": True}])
def test_incomplete_closing_history_is_retryable(kwargs):
    with query(**kwargs) as client, pytest.raises(ValueError, match="Incomplete SPY"):
        price_session(client, SESSION)


def test_intrinsic_settlement_does_not_incur_option_execution_fees():
    # Both the call and call wing settle ITM. Only four contracts traded.
    amounts = price_fly(500, 520, {"P": 1.5, "C": 1.0}, {"P": .1, "C": .2}, {"C": None, "P": None})
    assert amounts == {"gross_pnl_usd": "-780.000000", "commissions_usd": "0.00",
                       "fees_usd": "0.19", "net_pnl_usd": "-780.190000"}   # + TAF $0.01


def test_archived_session_with_no_option_bars_is_an_entry_gap():
    with query(empty_options=True) as client:
        assert price_session(client, SESSION) == (None, "missing_option_bars")
