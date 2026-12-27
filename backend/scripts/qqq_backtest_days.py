"""Reprice the registered QQQ first-hour spread with historical one-minute bars."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite

import httpx

import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from app.services.alpaca_option_costs import option_costs
from app.services.qqq_backtest_report import DAILY_FIELDS as FIELDS
from app.strategies.qqq_credit_spread.logic import ET, WIDTH, SessionPlan, first_hour_signal
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from scripts.daily_backtest import historical_bars


PARAMS = QqqSpreadParams()
MINUTE = timedelta(minutes=1)
CENT = Decimal("0.01")
PAIR_WINDOW = timedelta(minutes=2)
INTRINSIC_WINDOW = timedelta(minutes=15)


def _timestamp(bar):
    ts = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
    if ts.tzinfo is None:
        raise ValueError("Historical QQQ bar has no timezone")
    return ts


def _plan(session):
    day = date.fromisoformat(session["date"])
    opened = datetime.combine(day, time.fromisoformat(session["open"]), ET)
    closed = datetime.combine(day, time.fromisoformat(session["close"]), ET)
    return SessionPlan(day, opened, closed, closed.hour < 16, opened + timedelta(hours=1),
                       closed - timedelta(seconds=PARAMS.final_close_seconds),
                       closed - timedelta(seconds=PARAMS.close_deadline_seconds))


def _signal(stocks, plan):
    hour = []
    for bar in stocks:
        start = _timestamp(bar)
        if plan.open <= start < plan.entry:
            hour.append({"time": int(start.timestamp() * 1000), "open": bar.get("o"),
                         "high": bar.get("h"), "low": bar.get("l"), "close": bar.get("c"),
                         "volume": bar.get("v")})
    return first_hour_signal(hour, plan)


def _closes(bars, earliest, latest):
    """Eligible marks keyed by completion time (Alpaca timestamps mark bar start)."""
    values = {}
    for bar in bars:
        completed = _timestamp(bar) + MINUTE
        if earliest <= completed <= latest:
            value = bar.get("c")
            if isinstance(value, (float, int)) and isfinite(value) and value > 0:
                values[completed] = Decimal(str(value))
    return values


def _paired_marks(short_bars, long_bars, earliest, latest, pick):
    short = _closes(short_bars, earliest, latest)
    long = _closes(long_bars, earliest, latest)
    chosen = pick(short.keys() & long.keys(), default=None)
    if chosen is None:
        return None
    return short[chosen], long[chosen]


def _intrinsic(right, strike, spot):
    strike = Decimal(str(strike))
    return max(Decimal(0), strike - spot if right == "P" else spot - strike)


def _price(plan, stocks, load_options):
    """Price one session under both exit rules from the same bars and the same entry.

    Returns ``{"hold": row, "close": row}``: "hold" settles at the session close (the
    rule since 2026-12-16, ADR-0022); "close" is the previous 15:50 close, kept for
    comparison. Days that never open a spread are identical in both."""
    row = dict.fromkeys(FIELDS, "")
    row["date"] = plan.day.isoformat()
    signal, reason = _signal(stocks, plan)
    if signal is None:
        rule_skips = {"flat_first_hour", "short_strike_itm_at_entry", "nonpositive_long_strike"}
        return _same(dict(row, status="skipped" if reason in rule_skips else "missing", reason=reason))

    row.update(side="put" if signal.right == "P" else "call",
               short_strike=f"{signal.short_strike:g}", long_strike=f"{signal.long_strike:g}")
    options = load_options(signal)
    short = options.get(signal.short_symbol, [])
    long = options.get(signal.long_symbol, [])

    # The signal is fixed at 10:30. Use the first simultaneous pair of fresh marks.
    entry = _paired_marks(short, long, plan.entry + MINUTE,
                          plan.entry + timedelta(minutes=PARAMS.grace_minutes), min)
    if entry is None:
        return _same(dict(row, status="missing", reason="missing_paired_entry"))
    short_open, long_open = entry
    spread = short_open - long_open
    credit = spread.quantize(CENT)
    if spread < 0 or credit >= WIDTH:
        return _same(dict(row, status="missing", reason="incoherent_entry_mark"))
    if credit < Decimal(str(PARAMS.min_credit)):
        return _same(dict(row, status="skipped", reason="below_min_credit"))
    row["entry_credit"] = f"{credit:.2f}"
    return {"hold": _hold_to_expiry(plan, signal, stocks, row, credit, short_open),
            "close": _close_at_1550(plan, signal, stocks, short, long, row, credit, short_open)}


def _same(row):
    return {"hold": row, "close": dict(row)}


def _traded(row, credit, debit, method, commission, fees):
    gross = (credit - debit) * 100
    return dict(row, status="traded", exit_debit=f"{debit:.2f}", exit_method=method,
                gross_pnl_usd=f"{gross:.2f}", commissions_usd=f"{commission:.2f}", fees_usd=f"{fees:.2f}",
                net_pnl_usd=f"{gross - commission - fees:.2f}")


def _hold_to_expiry(plan, signal, stocks, row, credit, short_open):
    """Settle at the session close (16:00, or 13:00 on half days) on the last QQQ close.

    Both legs OTM keep the credit; both ITM lose the width. Short ITM and long not ITM is
    a pin day ("expiry_pin"): the short is assigned and the long expires, valued at the
    short leg's intrinsic value as if the delivered shares were closed at the close."""
    closes = _closes(stocks, plan.close - INTRINSIC_WINDOW, plan.close)
    if not closes:
        return dict(row, status="unresolved", reason="missing_expiry_close")
    spot = closes[max(closes)]
    short_value = _intrinsic(signal.right, signal.short_strike, spot)
    long_value = _intrinsic(signal.right, signal.long_strike, spot)
    debit = (short_value - long_value).quantize(CENT)
    method = "expiry_pin" if short_value > 0 and long_value == 0 else "expiry"
    # Only the two opening fills trade; expiry and assignment add no option fees.
    commission, fees = option_costs(buys=1, sells=1, sell_premium_usd=short_open * 100, finra_taf=True)
    return _traded(row, credit, debit, method, commission, fees)


def _close_at_1550(plan, signal, stocks, short, long, row, credit, short_open):
    """The previous rule: close at 15:50 (12:50 on half days), kept for comparison."""
    closing = _paired_marks(short, long, plan.final_close - PAIR_WINDOW, plan.final_close, max)
    if closing is not None and 0 <= closing[0] - closing[1] <= WIDTH:
        short_close, long_close = closing
        method = "bar"
    else:
        closes = _closes(stocks, plan.final_close - INTRINSIC_WINDOW, plan.final_close)
        if not closes:
            return dict(row, status="unresolved", reason="missing_exit_valuation")
        spot = closes[max(closes)]
        short_close = _intrinsic(signal.right, signal.short_strike, spot)
        long_close = _intrinsic(signal.right, signal.long_strike, spot)
        method = "intrinsic"

    debit = (short_close - long_close).quantize(CENT)
    # The opening short and closing long each produce option sale proceeds.
    commission, fees = option_costs(buys=2, sells=2, sell_premium_usd=(short_open + long_close) * 100,
                                    finra_taf=True)   # real fees: TAF is charged
    return _traded(row, credit, debit, method, commission, fees)


def price_bars(session: dict, stocks: list, options: dict, series: str = "close") -> dict:
    """Price one exchange session using raw Alpaca stock and OCC-keyed option bars.
    ``series`` is "hold" (hold to expiry) or "close" (the previous 15:50 close)."""
    return _price(_plan(session), stocks, lambda signal: options)[series]


def price_session(client: httpx.Client, session: dict) -> dict[str, dict]:
    """Fetch one SIP stock session and the selected option pair; price both series as
    ``{"hold": row, "close": row}``. HTTP failures propagate."""
    plan = _plan(session)
    span = {"start": plan.open.isoformat(), "end": plan.close.isoformat(),
            "timeframe": "1Min", "limit": 10_000}
    stocks = historical_bars(client, "/v2/stocks/bars", symbols="QQQ", feed="sip", adjustment="raw", **span)

    def load_options(signal):
        return historical_bars(client, "/v1beta1/options/bars",
                     symbols=f"{signal.short_symbol},{signal.long_symbol}", **span)

    return _price(plan, stocks.get("QQQ", []), load_options)
