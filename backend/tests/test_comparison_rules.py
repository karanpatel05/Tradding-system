"""scripts/comparison_rules.py: each rule on a hand-made day, half days, and missing data.

The rules were also run over every research day from 2024-01-19 to 2026-12-24 and matched
it, apart from the 2025-07-03 half day the user asked to correct (see the PR)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from scripts.comparison_rules import ET, RULES, Missing, Session, occ

FULL = Session(datetime(2026, 12, 23, 16, tzinfo=ET))
HALF = Session(datetime(2026, 12, 24, 13, tzinfo=ET))


def bar(t, o, c=None, h=None, low=None):
    c = o if c is None else c
    return {"t": t, "o": o, "c": c, "h": max(o, c) if h is None else h,
            "l": min(o, c) if low is None else low, "vw": o}


class Day:
    """A market whose prices are given by hand. ``quotes``: {symbol: [bar...]}."""

    def __init__(self, session, spot=(), quotes=None, spy_close=None):
        self.session, self.spot, self.quotes, self._close = session, list(spot), quotes or {}, spy_close
        self.asked = []

    def spy(self):
        return self.spot
    qqq = xsp = spx = spy

    def spy_close(self):
        return self._close

    def options(self, symbols, start, end):
        self.asked.append(symbols)
        return {s: [b for b in self.quotes[s] if start <= b["t"] <= end] for s in symbols if s in self.quotes}


def five_minute(session, opened, closed, settle, skip=()):
    """09:30 to the close: ``opened`` first, ``closed`` at 10:25, ``settle`` in the last bar."""
    out, t = [], session.at(9, 30)
    while t < session.close:
        price = settle if t >= session.at(10, 30) else closed if t == session.at(10, 25) else opened
        if f"{t:%H:%M}" not in skip:
            out.append(bar(t, opened if t == session.at(9, 30) else price, price))
        t += timedelta(minutes=5)
    return out


def quotes(session, root, side, short, long, prices, at=(10, 30)):
    t = session.at(*at)
    return {occ(root, session.day, side, k): [bar(t, p)] for k, p in zip((short, long), prices)}


# --- the 10:30 spreads --------------------------------------------------------------------

@pytest.mark.parametrize("key, opened, closed, settle, side, short, long, prices, pnl", [
    ("xsp_1w", 700, 702.4, 703, "P", 702, 701, (0.80, 0.45), 35.0),        # green, expires worthless
    ("xsp_1w", 700, 702.4, 701.6, "P", 702, 701, (0.80, 0.45), -5.0),      # 0.40 in the money
    ("xsp_2w", 700, 702.4, 690, "P", 702, 700, (0.80, 0.30), -150.0),      # the whole width
    ("xsp_1w", 700, 698.2, 697, "C", 699, 700, (0.70, 0.40), 30.0),        # red sells calls
    ("spx_5w", 7000, 7023, 7030, "P", 7020, 7015, (8.0, 6.2), 180.0),      # $5 strikes, away from spot
    ("spx_10w", 7000, 7023, 7030, "P", 7025, 7015, (9.0, 5.0), 400.0),     # the nearest $5 strike
])
def test_an_index_spread_is_held_to_settlement(key, opened, closed, settle, side, short, long, prices, pnl):
    root = "XSP" if key.startswith("xsp") else "SPXW"
    day = Day(FULL, five_minute(FULL, opened, closed, settle), quotes(FULL, root, side, short, long, prices))
    assert RULES[key](FULL, day).pnl == pnl


def test_a_flat_first_hour_trades_nothing():
    result = RULES["xsp_1w"](FULL, Day(FULL, five_minute(FULL, 700, 700, 705)))
    assert result.pnl is None and result.reason == "flat first hour"


@pytest.mark.parametrize("skip", ["09:30", "10:25", "15:55"])
def test_a_missing_bar_the_rule_needs_is_never_filled_in(skip):
    day = Day(FULL, five_minute(FULL, 700, 702.4, 703, skip=(skip,)),
              quotes(FULL, "XSP", "P", 702, 701, (0.80, 0.45)))
    with pytest.raises(Missing):
        RULES["xsp_1w"](FULL, day)


@pytest.mark.parametrize("prices", [(0.2, 1.3), (1.4, 0.3)])        # negative, or over the width
def test_option_prices_that_cannot_be_a_credit_are_not_prices(prices):
    day = Day(FULL, five_minute(FULL, 700, 702.4, 703), quotes(FULL, "XSP", "P", 702, 701, prices))
    with pytest.raises(Missing, match="don't fit together"):
        RULES["xsp_1w"](FULL, day)


def test_no_credit_is_no_trade():
    day = Day(FULL, five_minute(FULL, 700, 702.4, 703), quotes(FULL, "XSP", "P", 702, 701, (0.3, 0.3)))
    assert RULES["xsp_1w"](FULL, day).pnl is None


def test_a_day_without_index_bars_says_so():
    with pytest.raises(Missing, match="no index prices"):
        RULES["xsp_1w"](FULL, TwoIndexes(FULL, [], [], {}))


def test_no_option_trade_near_the_entry_is_missing():
    late = quotes(FULL, "XSP", "P", 702, 701, (0.8, 0.4), at=(10, 32))
    with pytest.raises(Missing, match="no option price at 10:30"):
        RULES["xsp_1w"](FULL, Day(FULL, five_minute(FULL, 700, 702.4, 703), late))


# --- QQQ ----------------------------------------------------------------------------------

def qqq_minutes(session, settle, after=None):
    """Opens 600, dips to 598.5, 10:29 closes 602.6; ``after`` prices the bars past the close."""
    out, t = [], session.at(9, 30)
    while t <= session.at(16):
        price = 600 if t < session.at(10) else 602.6 if t < session.at(10, 30) else settle
        if after is not None and t > session.close:
            price = after
        out.append(bar(t, price, low=598.5 if t == session.at(9, 45) else None))
        t += timedelta(minutes=1)
    return out


def test_qqq_sells_below_the_close_or_at_the_range_edge():
    spot = qqq_minutes(FULL, 601.7)
    q = quotes(FULL, "QQQ", "P", 602, 601, (0.9, 0.5)) | quotes(FULL, "QQQ", "P", 598, 597, (0.3, 0.2))
    assert RULES["qqq_1w"](FULL, Day(FULL, spot, q)).pnl == 10.0      # 0.40 credit - 0.30
    assert RULES["qqq_re_1w"](FULL, Day(FULL, spot, q)).pnl == 10.0   # 0.10 credit, worthless


def test_a_half_day_settles_at_one_not_after_hours():
    spot = qqq_minutes(HALF, 603, after=590)
    day = Day(HALF, spot, quotes(HALF, "QQQ", "P", 602, 601, (0.9, 0.5)))
    assert RULES["qqq_1w"](HALF, day).pnl == 40.0


def test_qqq_says_when_it_settled_a_little_early():
    q = quotes(FULL, "QQQ", "P", 602, 601, (0.9, 0.5))
    until = lambda h, m: [b for b in qqq_minutes(FULL, 603) if b["t"] <= FULL.at(h, m)]  # noqa: E731
    assert RULES["qqq_1w"](FULL, Day(FULL, until(15, 57), q)).note == "settled on the 15:57 price"
    assert RULES["qqq_1w"](FULL, Day(FULL, until(15, 59), q)).note == ""


def test_qqq_needs_a_price_at_the_close():
    spot = [b for b in qqq_minutes(FULL, 603) if b["t"] < FULL.at(15, 30)]
    with pytest.raises(Missing, match="at the close"):
        RULES["qqq_1w"](FULL, Day(FULL, spot, quotes(FULL, "QQQ", "P", 602, 601, (0.9, 0.5))))


# --- the 10:00 SPX put spread --------------------------------------------------------------

def put_day(session, path, settle=7001.0):
    """``path``: {minutes after 10:00: spread value}; the long leg is always 1.00."""
    spot = five_minute(session, 7000, 7001, settle)
    t = session.at(10)
    return Day(session, spot, {
        occ("SPXW", session.day, "P", 7000): [bar(t + timedelta(minutes=m), v + 1) for m, v in path.items()],
        occ("SPXW", session.day, "P", 6990): [bar(t + timedelta(minutes=m), 1.0) for m in path]})


def test_the_put_spread_takes_a_quarter_of_the_credit():
    assert RULES["spx_put_10am"](FULL, put_day(FULL, {0: 4.0, 5: 3.1, 9: 2.9})).pnl == 110.0


def test_the_put_spread_settles_when_the_target_never_trades():
    assert RULES["spx_put_10am"](FULL, put_day(FULL, {0: 4.0, 5: 5.0}, settle=6994)).pnl == -200.0


def test_the_put_spread_ignores_prices_after_an_early_close():
    day = put_day(HALF, {0: 4.0, 180: 1.0}, settle=6980)       # 13:00 is after the last minute
    assert RULES["spx_put_10am"](HALF, day).pnl == -600.0


def test_a_late_first_price_is_missing():
    with pytest.raises(Missing, match="10:00"):
        RULES["spx_put_10am"](FULL, put_day(FULL, {3: 4.0, 9: 1.0}))


# --- the SPY straddle ----------------------------------------------------------------------

def straddle(session, call, put, closed):
    entry = session.at(9, 45)
    legs = {occ("SPY", session.day, right, 700): [bar(entry, first), *later]
            for right, (first, later) in {"C": call, "P": put}.items()}
    return Day(session, [bar(entry, 700.3)], legs, spy_close=closed)


def test_a_straddle_leg_stops_at_one_and_a_half_times():
    t = FULL.at(11)
    # call: stopped at 3.00 (2 fees); put expires worthless (1 fee)
    day = straddle(FULL, (2.0, [bar(t, 2.5, h=3.2)]), (1.0, []), 701)
    assert RULES["spy_straddle"](FULL, day).pnl == round((2 - .02 - 3.02 + 1 - .02) * 100 - .105, 2)


def test_a_straddle_stop_that_opens_through_fills_at_the_open():
    day = straddle(FULL, (2.0, [bar(FULL.at(11), 3.6)]), (1.0, []), 701)
    assert RULES["spy_straddle"](FULL, day).pnl == round((2 - .02 - 3.62 + 1 - .02) * 100 - .105, 2)


def test_a_straddle_held_to_expiry_pays_the_move():
    day = straddle(FULL, (2.0, []), (1.0, []), 701.5)          # the call expires 1.50 in the money
    assert RULES["spy_straddle"](FULL, day).pnl == round((2 - .02 - 1.5 + 1 - .02) * 100 - .105, 2)


def test_a_straddle_ignores_prices_after_an_early_close():
    day = straddle(HALF, (2.0, [bar(HALF.at(13, 5), 9.0)]), (1.0, []), 700)
    assert RULES["spy_straddle"](HALF, day).pnl == round((2 - .02 + 1 - .02) * 100 - .07, 2)


def test_a_straddle_without_an_entry_price_is_missing():
    day = straddle(FULL, (2.0, []), (1.0, []), 700)
    day.quotes.pop(occ("SPY", FULL.day, "P", 700))
    with pytest.raises(Missing):
        RULES["spy_straddle"](FULL, day)


# --- one missing XSP bar ------------------------------------------------------------------

class TwoIndexes(Day):
    def __init__(self, session, xsp, spx, quotes):
        super().__init__(session, xsp, quotes)
        self._spx = spx

    def spx(self):
        return self._spx


def one_gap(opened, closed, settle, skip=("09:30",), spx_skip=(), prices=(0.80, 0.45), off=0.0):
    xsp = five_minute(FULL, opened, closed, settle, skip=skip)
    xsp[10]["o"] += off
    spx = [{"t": b["t"], **{k: b[k] * 10 for k in "ohlc"}}
           for b in five_minute(FULL, opened, closed, settle, skip=spx_skip)]
    return TwoIndexes(FULL, xsp, spx, quotes(FULL, "XSP", "P", 702, 701, prices))


def test_a_missing_open_comes_from_spx_when_it_cannot_matter():
    result = RULES["xsp_1w"](FULL, one_gap(700, 702.4, 703))
    assert result.pnl == 35.0 and result.note == "09:30 open from SPX/10"


@pytest.mark.parametrize("day, why", [
    (one_gap(702.25, 702.4, 703), "the first hour's direction would flip"),
    (one_gap(702.1, 702.4, 703, off=0.35), "that day's bars differ by more than the usual margin"),
    (one_gap(700, 702.15, 703, skip=("10:25",)), "the strike would move"),
    (one_gap(700, 702.4, 701.9, skip=("15:55",)), "the settlement is inside the spread"),
])
def test_a_missing_bar_that_could_change_the_result_leaves_the_day_out(day, why):
    with pytest.raises(Missing, match="depends on it"):
        RULES["xsp_1w"](FULL, day)


@pytest.mark.parametrize("skip, spx_skip", [(("09:30", "11:00"), ()), (("09:30",), ("09:30",))])
def test_two_missing_bars_or_no_spx_bar_leave_the_day_out(skip, spx_skip):
    with pytest.raises(Missing, match="first hour"):
        RULES["xsp_1w"](FULL, one_gap(700, 702.4, 703, skip=skip, spx_skip=spx_skip))


def test_a_complete_day_never_looks_at_spx():
    day = Day(FULL, five_minute(FULL, 700, 702.4, 703), quotes(FULL, "XSP", "P", 702, 701, (0.80, 0.45)))
    day.spx = lambda: pytest.fail("asked for SPX")
    assert RULES["xsp_1w"](FULL, day).note == ""
