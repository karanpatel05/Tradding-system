"""Price one SPY iron fly at historical marks with Alpaca option execution costs."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

import httpx

from app.services.alpaca_option_costs import option_costs
from app.options.blackscholes import bs_price, implied_vol
from app.strategies.qqq_credit_spread.logic import occ_symbol
from scripts.daily_backtest import historical_bars


ET = ZoneInfo("America/New_York")
ENTRY = time(9, 45)
ENTRY_WINDOW = timedelta(minutes=10)


def _stock_bars(client, timeframe, span):
    query = dict(span, timeframe=timeframe, symbols="SPY", adjustment="raw", feed="sip")
    try:
        data = historical_bars(client, "/v2/stocks/bars", **query)
    except httpx.HTTPStatusError as exc:
        # The Research study uses IEX when the account lacks SIP entitlement.
        if exc.response.status_code != 403:
            raise
        query["feed"] = "iex"
        data = historical_bars(client, "/v2/stocks/bars", **query)
    return data.get("SPY", [])


def _timestamp(bar):
    return datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))


def _entry_bar(bars, entry):
    return min((b for b in bars if entry <= _timestamp(b) <= entry + ENTRY_WINDOW),
               key=_timestamp, default=None)


def _has_closing_bars(bars, close):
    return any(close - timedelta(minutes=5) <= _timestamp(b) <= close for b in bars)


def _intrinsic(kind, spot, strike):
    return max(0.0, spot - strike if kind == "C" else strike - spot)


def _stop_fill(bars, entry, close, entry_price):
    stop = 1.5 * entry_price
    # Match the saved study's minute-high trigger and gap-through open, including
    # the minute after the equity close. A held leg expires at intrinsic value.
    for bar in sorted(bars, key=_timestamp):
        if entry < _timestamp(bar) <= close + timedelta(minutes=1) and bar["h"] >= stop:
            return round(max(stop, bar["o"]), 4)
    return None


def _px(value) -> str:
    """A leg price exactly as ``price_fly`` uses it (rounded to four decimals)."""
    return f"{Decimal(str(round(value, 4))):.4f}"


def fly_detail(body, spot, spot_close, short_entries, wing_entries, stop_fills, wing_sources) -> dict[str, str]:
    """Strikes, leg entry/exit prices and exit methods behind one priced fly.

    Every price is the rounded value ``price_fly`` values, so 100 x (short entries -
    short exits - wing entries + wing exits) reproduces gross_pnl_usd exactly. Wings
    expire at intrinsic; a short exits at its stop fill or else expires at intrinsic.
    ``wing_sources`` says whether a wing's entry is a traded VWAP ("market") or a
    Black-Scholes estimate ("model") when that wing had no entry bar."""
    out = {"spot_entry": f"{round(spot, 4):.4f}", "spot_close": f"{round(spot_close, 4):.4f}",
           "body_strike": f"{body:g}", "call_wing_strike": f"{body + 10:g}", "put_wing_strike": f"{body - 10:g}"}
    for kind, name in (("C", "call"), ("P", "put")):
        wing = body + 10 if kind == "C" else body - 10
        stopped = stop_fills[kind] is not None
        out[f"short_{name}_entry"] = _px(short_entries[kind])
        out[f"long_{name}_entry"] = _px(wing_entries[kind])
        out[f"long_{name}_source"] = wing_sources[kind]
        out[f"short_{name}_exit"] = _px(stop_fills[kind] if stopped else _intrinsic(kind, spot_close, body))
        out[f"long_{name}_exit"] = _px(_intrinsic(kind, spot_close, wing))
        out[f"short_{name}_exit_method"] = "stop" if stopped else "expiry"
    return out


def price_fly(body, spot_close, short_entries, wing_entries, stop_fills) -> dict[str, str]:
    """Value one $10-wing fly. A missing stop fill means that short expires at intrinsic."""
    gross_points = Decimal(0)
    short_premiums = Decimal(0)
    buybacks = 0
    for kind, wing in (("C", body + 10), ("P", body - 10)):
        entry = Decimal(str(round(short_entries[kind], 4)))
        short_premiums += entry
        buyback = stop_fills[kind]
        if buyback is None:
            short_exit = _intrinsic(kind, spot_close, body)
        else:
            short_exit = buyback
            buybacks += 1
        gross_points += (entry - Decimal(str(round(short_exit, 4)))
                         - Decimal(str(round(wing_entries[kind], 4)))
                         + Decimal(str(round(_intrinsic(kind, spot_close, wing), 4))))
    gross = gross_points * 100
    if not gross.is_finite():
        raise ValueError("Invalid SPY option prices")
    # Two sold body legs, two purchased wings, and a purchase for each stopped short.
    # Expiry is valued at intrinsic and generates no further option execution.
    commissions, fees = option_costs(buys=2 + buybacks, sells=2, sell_premium_usd=short_premiums * 100)
    return {"gross_pnl_usd": f"{gross:.6f}", "commissions_usd": f"{commissions:.2f}",
            "fees_usd": f"{fees:.2f}", "net_pnl_usd": f"{gross - commissions - fees:.6f}"}


def price_session(client: httpx.Client, session: dict) -> tuple[dict[str, str] | None, str | None]:
    """Return daily P&L components or an entry-gap reason. Incomplete retrieval raises."""
    day = date.fromisoformat(session["date"])
    entry = datetime.combine(day, ENTRY, ET)
    close = datetime.combine(day, time.fromisoformat(session["close"]), ET)
    # The final relevant bar opens one minute after the exchange close. Bounding
    # the request also avoids querying the provider's embargoed/future hours.
    span = {"start": f"{day}T00:00:00Z", "end": (close + timedelta(minutes=1)).isoformat(),
            "limit": 10_000}
    stock = _stock_bars(client, "1Min", span)
    daily = [b for b in _stock_bars(client, "1Day", span)
             if _timestamp(b).astimezone(ET).date() == day]
    if (len(daily) != 1 or not isfinite(daily[0]["c"]) or daily[0]["c"] <= 0
            or not _has_closing_bars(stock, close)):
        raise ValueError(f"Incomplete SPY closing data for {day}")
    spot_close = round(daily[0]["c"], 4)
    stock_entry = _entry_bar(stock, entry)
    if not stock_entry:
        return None, "no_stock_entry"
    spot = stock_entry["vw"]
    if not isfinite(spot) or spot <= 0:
        raise ValueError(f"Invalid SPY entry price for {day}")
    body = round(spot)
    strikes = {"C": body + 10, "P": body - 10}
    short_symbols = {k: occ_symbol(day, k, body, "SPY") for k in strikes}
    wing_symbols = {k: occ_symbol(day, k, strike, "SPY") for k, strike in strikes.items()}
    symbols = sorted([*short_symbols.values(), *wing_symbols.values()])
    options = historical_bars(client, "/v1beta1/options/bars", timeframe="1Min", symbols=",".join(symbols), **span)
    # An unsuccessful entry is an explicit data gap and gets retried by the
    # daily refresher. Closing coverage is required before valuing an entered fly.
    body_bars = {k: options.get(sym, []) for k, sym in short_symbols.items()}
    if not all(body_bars.values()):
        return None, "missing_option_bars"
    bars = {k: _entry_bar(v, entry) for k, v in body_bars.items()}
    if not all(bars.values()):
        return None, "no_option_entry"
    if not any(_has_closing_bars(bars, close) for bars in options.values()):
        # An opening ATM fly can be far from the money by the close. Check the
        # closing ATM contracts to distinguish a quiet fly from an incompletely
        # published option day.
        closing_atm = sorted(occ_symbol(day, k, round(spot_close), "SPY") for k in strikes)
        check = historical_bars(client, "/v1beta1/options/bars", timeframe="1Min",
                      symbols=",".join(closing_atm), **dict(span, start=(close - timedelta(minutes=5)).isoformat()))
        if not any(_has_closing_bars(bars, close) for bars in check.values()):
            raise ValueError(f"Incomplete SPY option closing data for {day}")
    premiums = {k: bar["vw"] for k, bar in bars.items()}
    if any(not isfinite(p) or p <= 0 for p in premiums.values()):
        return None, "bad_entry_price"

    years = (close - entry).total_seconds() / (365 * 86400)
    vols = [implied_vol(p, spot, body, years, 0, k, lo=0.0001, hi=10, tol=1e-10)
            for k, p in premiums.items() if p > _intrinsic(k, spot, body) + 1e-6]
    available = [vol for vol in vols if vol is not None]
    iv = sum(available) / len(available) if available else 0
    wing_entries = {}
    wing_sources = {}
    stop_fills = {}
    for k, strike in strikes.items():
        stop_fills[k] = _stop_fill(body_bars[k], entry, close, premiums[k])
        wing = _entry_bar(options.get(wing_symbols[k], []), entry)
        traded = bool(wing and wing["vw"] > 0)
        wing_entries[k] = wing["vw"] if traded else bs_price(spot, strike, years, iv, 0, k)
        wing_sources[k] = "market" if traded else "model"
    amounts = price_fly(body, spot_close, premiums, wing_entries, stop_fills)
    detail = fly_detail(body, spot, spot_close, premiums, wing_entries, stop_fills, wing_sources)
    return {**amounts, **detail}, None
