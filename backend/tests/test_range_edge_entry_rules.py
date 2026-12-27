"""strategies/qqq_range_edge/entry_rules.py: may range-edge enter now? Made-up days and prices."""
from __future__ import annotations

import ast
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.strategies.qqq_range_edge import entry_rules as R

ET = ZoneInfo("America/New_York")
DAY = date(2027, 1, 20)


def at(h, m=0, s=0):
    return datetime(2027, 1, 20, h, m, s, tzinfo=ET)


START, UNTIL, ROW_BY = at(10, 31), at(15), at(10, 40, 5)


def signal(**change):
    """Green first hour, 498.4 to 503.2, closing at 502.6: main sells the 502 put."""
    return {"session_date": "2027-01-20", "right": "P", "short_strike": 502.0, "long_strike": 501.0,
            "first_hour_high": 503.2, "first_hour_low": 498.4, **change}


def main(status="open", **data):
    return status, {"signal": signal(), "sized_qty": 3, "entry_quantity": 3, **data}


ALL = ["pending", "entering", "open", "closing", "closed", "expiry_pending", "settled", "shares_open", "error",
       "skipped", "missed", "failed"]


# --- the last entry time ------------------------------------------------------------------

def test_a_wait_becomes_a_no_with_its_reason_only_at_the_last_entry_time():
    wait = R.Answer(R.WAIT, "the main spread goes first")
    assert R.last_word(wait, UNTIL - timedelta(seconds=1), UNTIL) is wait
    no = R.last_word(wait, UNTIL, UNTIL)
    assert (no.decision, no.alert) == ("no", True) and no.reason == "No entry today: the main spread goes first"
    go = R.Answer(R.GO, "its turn")
    assert R.last_word(go, UNTIL + timedelta(hours=1), UNTIL) is go


# --- the strikes --------------------------------------------------------------------------

@pytest.mark.parametrize("status", [s for s in ALL if s != "pending"])
def test_mains_strikes_count_from_entering_on(status):
    pick = R.strikes(DAY, at(10, 30, 9), main(status), row_by=ROW_BY)
    assert pick.answer.go and pick.right == "P" and not pick.own
    assert (pick.strikes.short, pick.strikes.long, pick.strikes.moved) == (498.0, 497.0, 0)


def test_a_signal_on_a_pending_day_is_not_used_even_late():
    """After a restart a pending day works its signal out again and may replace it."""
    for now in (at(10, 30, 9), at(14, 59)):
        pick = R.strikes(DAY, now, main("pending"), row_by=ROW_BY, own=signal())
        assert pick.answer.decision == R.WAIT and pick.strikes is None and "still change" in pick.answer.reason
    moved = signal(short_strike=500.0)                     # the corrected bar, once main has sent
    pick = R.strikes(DAY, at(10, 33), ("entering", {"signal": moved}), row_by=ROW_BY)
    assert (pick.strikes.short, pick.strikes.distance) == (498.0, 2)


@pytest.mark.parametrize("right, short, want, moved", [
    ("P", 502.0, 498.0, 0), ("P", 500.0, 498.0, 0), ("P", 499.0, 497.0, 1), ("P", 498.0, 496.0, 2),
    ("C", 500.0, 504.0, 0), ("C", 502.0, 504.0, 0), ("C", 503.0, 505.0, 1), ("C", 504.0, 506.0, 2)])
def test_it_never_shares_a_contract_with_main(right, short, want, moved):
    out = -1 if right == "P" else 1
    row = ("open", {"signal": signal(right=right, short_strike=short, long_strike=short + out)})
    got = R.strikes(DAY, at(10, 32), row, row_by=ROW_BY).strikes
    assert (got.short, got.moved) == (want, moved)
    assert not {got.short, got.long} & {short, short + out}


def test_it_works_mains_strikes_out_itself_only_when_main_never_will():
    own = signal(short_strike=501.0)
    assert R.strikes(DAY, ROW_BY, None, row_by=ROW_BY, own=own).answer.decision == R.WAIT
    late = R.strikes(DAY, ROW_BY + timedelta(seconds=1), None, row_by=ROW_BY, own=own)
    assert late.answer.go and late.own and late.strikes.short == 498.0
    for status in ("skipped", "missed", "failed"):
        assert R.strikes(DAY, at(10, 32), (status, {}), row_by=ROW_BY, own=own).own
        assert R.strikes(DAY, at(10, 32), (status, {}), row_by=ROW_BY).answer.decision == R.WAIT    # not ready
        assert not R.strikes(DAY, at(10, 32), main(status), row_by=ROW_BY, own=own).own             # main has one
    for status in ("entering", "open", "error"):           # sent, yet no signal: something is wrong
        assert R.strikes(DAY, at(10, 32), (status, {}), row_by=ROW_BY, own=own).answer.decision == R.WAIT


@pytest.mark.parametrize("bad", [
    {"session_date": "2027-01-19"}, {"right": "X"}, {"short_strike": None}, {"first_hour_low": "abc"},
    {"first_hour_low": 0}, {"first_hour_high": float("nan")}, {"first_hour_high": 400.0}, {"short_strike": 502.5}])
def test_a_signal_that_cannot_be_used_waits(bad):
    pick = R.strikes(DAY, at(10, 32), ("open", {"signal": signal(**bad)}), row_by=ROW_BY)
    assert pick.answer.decision == R.WAIT and pick.strikes is None
    gone = signal()
    del gone["first_hour_high"]
    assert R.strikes(DAY, at(10, 32), ("open", {"signal": gone}), row_by=ROW_BY).answer.decision == R.WAIT


# --- its turn -----------------------------------------------------------------------------

def test_it_starts_when_main_is_done_or_at_1031():
    early = at(10, 30, 12)
    assert R.may_start(early, main("open"), start=START, xsp=None).go
    for row in (main("entering"), main("open", entry_working=True), main("open", unsettled=[{"id": "a"}]),
                main("pending"), None, main("somethingnew")):
        assert R.may_start(early, row, start=START, xsp=None).decision == R.WAIT
        assert R.may_start(START - timedelta(milliseconds=1), row, start=START, xsp=None).decision == R.WAIT
        assert R.may_start(START, row, start=START, xsp=None).go


@pytest.mark.parametrize("xsp, go", [
    (None, True), ("open", True), ("settled", True), ("closed", True), ("skipped", True), ("missed", True),
    ("failed", True), ("killed", True), ("error", True), ("waiting", False), ("entering", False), ("newword", False)])
def test_it_waits_for_an_xsp_entry_however_late(xsp, go):
    for now in (START, at(14, 59)):
        answer = R.may_start(now, main("open"), start=START, xsp=xsp)
        assert answer.go is go and (go or "XSP" in answer.reason)


# --- the money ----------------------------------------------------------------------------

@pytest.mark.parametrize("row, unfilled", [
    (main("entering"), 3),                                                      # nothing recorded yet
    (main("entering", entry_quantity=2), 3),
    (main("open", entry_target=3, entry_quantity=1, entry_working=True), 2),
    (main("open", entry_target=3, entry_quantity=3, entry_working=True), 0),
    (main("open", entry_target=3, entry_quantity=5, entry_working=True), 0),    # filled more than wanted
    (main("open", entry_quantity=1, unsettled=[{"id": "a"}]), 2),               # an order whose end isn't known
    (main("open", entry_quantity=1), 0),                                        # over, part filled: that's all
    (main("closed"), 0), (main("skipped"), 0), (main("missed"), 0),
    (main("entering", sized_qty=None), None), (main("entering", sized_qty=0), None),
    (main("open", entry_working=True, entry_target="3"), None),
    (main("open", entry_working=True, entry_target=3, entry_quantity="1"), None),
    (main("pending"), None), (main("newword"), None), (None, None)])
def test_what_main_may_still_need(row, unfilled):
    assert R.main_unfilled(row, running=True) == unfilled


def test_main_counts_in_full_when_nothing_keeps_its_row_up_to_date():
    row = main("open", entry_target=3, entry_quantity=2, entry_working=True)
    assert R.main_unfilled(row, running=True) == 1 and R.main_unfilled(row, running=False) == 3
    assert R.main_unfilled(main("open"), running=False) == 0          # its entry had ended


@pytest.mark.parametrize("spreads", [1, 3, 10])
@pytest.mark.parametrize("unfilled", [0, 1, 3, 10])
def test_the_money_covers_both_to_the_dollar(spreads, unfilled):
    need = 100.0 * (spreads + unfilled)
    assert R.money(need, spreads, unfilled).go
    short = R.money(need - 0.01, spreads, unfilled)
    assert short.decision == R.WAIT and f"${need:,.0f}" in short.reason
    assert ("main spread" in short.reason) is (unfilled > 0)


@pytest.mark.parametrize("power", [None, float("nan"), float("inf"), "900", True, -1.0, 0.0])
def test_money_that_cannot_be_read_or_isnt_there_waits(power):
    assert R.money(power, 1, 0).decision == R.WAIT
    assert R.money(1e9, 1, None).decision == R.WAIT                   # main's need isn't known


def test_no_size_is_a_mistake_of_the_caller():
    with pytest.raises(ValueError):
        R.money(1000.0, 0, 0)


# --- the account --------------------------------------------------------------------------

MINE = ("QQQ270120P00498000", "QQQ270120P00497000")
OTHER = "QQQ270120P00502000"


def order(symbol=None, legs=(), status="new"):
    return {"symbol": symbol, "status": status, "legs": [{"symbol": s} for s in legs] or None}


def test_an_account_without_its_contracts_is_fine():
    assert R.account(MINE, {OTHER: {"qty": -1}, "QQQ": {"qty": 100}},
                     [order(legs=(OTHER, "QQQ270120P00501000"))]).go
    assert R.account(MINE, {}, []).go
    assert R.account(MINE, {MINE[0]: {"qty": 0}}, []).go


@pytest.mark.parametrize("positions, orders, word", [
    ({MINE[0]: {"qty": -1}}, [], "holds"), ({MINE[1]: {"qty": 1}}, [], "holds"),
    ({MINE[1]: {}}, [], "holds"),                                     # there, but how many isn't known
    ({"QQQ   270120P00498000": {"qty": 2}}, [], "holds"),             # Alpaca's padded spelling
    ({}, [order(MINE[0])], "working order"), ({}, [order(legs=(OTHER, MINE[1]))], "working order"),
    ({}, [order(MINE[0], status="partially_filled")], "working order"),
    ({}, [order(MINE[0], status="pending_cancel")], "working order"),
    ({}, [order(MINE[0], status=None)], "working order"),
    (None, [], "can't be read"), ({}, None, "can't be read")])
def test_anything_on_its_contracts_or_a_failed_read_waits_and_alerts(positions, orders, word):
    answer = R.account(MINE, positions, orders)
    assert (answer.decision, answer.alert) == (R.WAIT, True) and word in answer.reason


@pytest.mark.parametrize("status", ["filled", "canceled", "expired", "rejected", "replaced", "done_for_day"])
def test_an_order_that_is_over_does_not_count(status):
    assert R.account(MINE, {}, [order(MINE[0], status=status)]).go


def test_it_needs_exactly_its_two_contracts():
    for contracts in ((MINE[0],), (MINE[0], MINE[0]), (MINE[0], "")):
        with pytest.raises(ValueError):
            R.account(contracts, {}, [])


# --- pure ---------------------------------------------------------------------------------

def test_it_imports_only_the_strike_rule_and_loads_no_broker_or_price_code():
    tree = ast.parse(Path(R.__file__).read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names == {"__future__", "math", "collections.abc", "dataclasses", "datetime", "app.strategies.qqq_range_edge"}
    code = ("import sys, app.strategies.qqq_range_edge.entry_rules; "
            "print([m for m in sys.modules if m.startswith(('app.broker', 'app.tastytrade', 'app.marketdata'))])")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]", done.stdout
