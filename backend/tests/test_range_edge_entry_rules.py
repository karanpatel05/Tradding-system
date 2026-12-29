"""strategies/qqq_range_edge/entry_rules.py: may range-edge enter now? Made-up days and prices."""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.strategies.qqq_range_edge import entry_rules as R
from tests._subprocess import run_python

ET = ZoneInfo("America/New_York")
DAY = date(2027, 1, 20)


def at(h, m=0, s=0):
    return datetime(2027, 1, 20, h, m, s, tzinfo=ET)


START, UNTIL, START_BY = at(10, 31), at(15), at(10, 40)


def signal(**change):
    """Green first hour, 498.4 to 503.2, closing at 502.6: main sells the 502 put."""
    return {"session_date": "2027-01-20", "right": "P", "short_strike": 502.0, "long_strike": 501.0,
            "first_hour_high": 503.2, "first_hour_low": 498.4, **change}


def main(status="open", running=True, **data):
    return R.Main(status, {"signal": signal(), "sized_qty": 3, "entry_quantity": 3, **data}, running, START_BY)


def bare(status=None, running=True, **data):
    """A day without a signal, or no day at all."""
    return R.Main(status, data, running, START_BY)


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

@pytest.mark.parametrize("status", [s for s in ALL if s not in ("pending", "missed")])
def test_mains_strikes_count_from_entering_on(status):
    pick = R.strikes(DAY, at(10, 30, 9), main(status))
    assert pick.answer.go and pick.right == "P" and not pick.own
    assert (pick.strikes.short, pick.strikes.long, pick.strikes.moved) == (498.0, 497.0, 0)


def test_a_signal_on_a_pending_day_is_not_used_even_late():
    """After a restart a pending day works its signal out again and may replace it."""
    waiting = {"entry_waiting": {"kind": "bars"}}           # such a day is taken up again
    for now in (at(10, 30, 9), at(14, 59)):
        for row in (main("pending"), main("pending", **waiting), main("pending", False, **waiting)):
            pick = R.strikes(DAY, now, row, own=signal())
            assert pick.answer.decision == R.WAIT and pick.strikes is None and "still change" in pick.answer.reason
    corrected = bare("entering", signal=signal(short_strike=500.0))        # once main has sent
    pick = R.strikes(DAY, at(10, 33), corrected)
    assert (pick.strikes.short, pick.strikes.distance) == (498.0, 2)


LOST = [{"ref": "x", "next": "2027-01-20T10:31:00-05:00"}]


@pytest.mark.parametrize("data, unfilled, uses", [
    ({}, 0, 0), ({"lost": []}, 0, 0),
    ({"lost": LOST}, 3, 3), ({"lost": "?"}, 3, 3),                   # it can still fill; or not readable
    ({"lost": LOST, "late_filled": 1}, 3, 3),                        # one found, another still looked for
    ({"late_filled": 0}, 0, 0),                                      # found and cancelled without a fill
    ({"late_filled": 1}, 0, 1), ({"late_filled": 3}, 0, 3),          # its money is used up already
    ({"late_filled": None}, 0, 3), ({"late_filled": "?"}, 0, 3), ({"late_filled": -1}, 0, 3),
    ({"lost": LOST, "sized_qty": None}, None, None)])
def test_an_order_main_gave_up_as_lost_keeps_its_money_and_its_place(data, unfilled, uses):
    """Its day is "skipped", so range-edge doesn't wait for it; but the order can still land."""
    for running in (True, False):
        day = bare("skipped", running, **{"sized_qty": 3, "signal": signal(), **data})
        for now in (at(10, 30, 40), at(12)):
            assert day.finished(now) and R.may_start(now, day, start=START, xsp=None).go
            assert (day.unfilled(now), day.uses(now)) == (unfilled, uses)
            assert R.strikes(DAY, now, day).answer.go


@pytest.mark.parametrize("status", ["open", "closing", "closed", "expiry_pending", "settled"])
@pytest.mark.parametrize("held, unfilled", [(3, 0), (2, 1), (0, 3), (4, 0), (None, None), ("?", None), (-1, None)])
def test_what_main_holds_beside_a_lost_order_needs_no_money_a_second_time(status, held, unfilled):
    """It landed just after the last look: held and booked, and still named as lost."""
    for running in (True, False):
        day = main(status, running, lost=LOST, entry_quantity=held)
        assert (day.unfilled(at(12)), day.uses(at(12))) == (unfilled, 3)
    assert main(status, entry_quantity=held).unfilled(at(12)) == 0        # nothing lost: as before


@pytest.mark.parametrize("day, uses", [
    (main("pending"), 3), (main("entering"), 3), (main("open"), 3), (main("settled"), 3), (main("skipped"), 0),
    (main("missed"), 0), (main("failed"), 0), (bare("entering"), None), (bare(), None)])
def test_what_main_uses_of_the_limit_for_both(day, uses):
    assert day.uses(at(10, 32)) == uses
    assert bare(running=False).uses(START_BY + timedelta(seconds=1)) == 0


def test_a_day_stopped_before_it_began_never_starts():
    """Main paused seconds after 10:30: its row stays "pending" all day, and after its grace a new
    start would only save it as missed. Range-edge doesn't wait for it until 15:00."""
    late = START_BY + timedelta(seconds=1)
    for row in (bare("pending", running=False), main("pending", False)):
        for now in (at(10, 30, 9), START_BY):
            assert not row.never_starts(now) and not row.finished(now) and row.unfilled(now) != 0
            assert R.strikes(DAY, now, row, own=signal()).answer.decision == R.WAIT
        assert row.never_starts(late) and row.finished(late) and row.unfilled(late) == 0
        assert R.strikes(DAY, late, row).answer.decision == R.WAIT      # its saved signal doesn't count
        other = signal(right="C", short_strike=503.0)
        pick = R.strikes(DAY, late, row, own=other)
        assert pick.answer.go and pick.own and pick.right == "C"
        assert R.may_start(late, row, start=START, xsp=None).go
    for row in (bare("pending"), bare("pending", False, entry_waiting={"kind": "gate"}), bare("entering", False)):
        assert not row.never_starts(at(14, 59)) and not row.finished(at(14, 59))


@pytest.mark.parametrize("right, short, want, moved", [
    ("P", 502.0, 498.0, 0), ("P", 500.0, 498.0, 0), ("P", 499.0, 497.0, 1), ("P", 498.0, 496.0, 2),
    ("C", 500.0, 504.0, 0), ("C", 502.0, 504.0, 0), ("C", 503.0, 505.0, 1), ("C", 504.0, 506.0, 2)])
def test_it_never_shares_a_contract_with_main(right, short, want, moved):
    out = -1 if right == "P" else 1
    day = bare("open", signal=signal(right=right, short_strike=short, long_strike=short + out))
    got = R.strikes(DAY, at(10, 32), day).strikes
    assert (got.short, got.moved) == (want, moved)
    assert not {got.short, got.long} & {short, short + out}


def test_without_a_saved_day_it_waits_unless_main_can_never_begin_one():
    own, late = signal(short_strike=501.0), START_BY + timedelta(seconds=1)
    assert R.strikes(DAY, START_BY, bare(running=False), own).answer.decision == R.WAIT    # it may be switched on
    for now in (late, at(14, 59)):                          # running but slow: its first order can still come
        assert R.strikes(DAY, now, bare(), own).answer.decision == R.WAIT
        assert bare().unfilled(now) is None and not bare().finished(now)
    alone = bare(running=False)
    pick = R.strikes(DAY, late, alone, own)
    assert pick.answer.go and pick.own and pick.strikes.short == 498.0
    # The other rules agree, so range-edge can trade on a day when main is off.
    assert R.may_start(late, alone, start=START, xsp=None).go and alone.unfilled(late) == 0
    assert R.money(R.WORST, 1, alone.unfilled(late)).go


def test_it_works_mains_strikes_out_itself_when_main_ended_without_a_signal():
    own = signal(short_strike=501.0)
    for status in ("skipped", "missed", "failed"):
        assert R.strikes(DAY, at(10, 32), bare(status), own).own
        assert R.strikes(DAY, at(10, 32), bare(status)).answer.decision == R.WAIT        # not ready yet
        # A day that began and ended has main's real signal; one that never began doesn't count.
        assert R.strikes(DAY, at(10, 32), main(status), own).own is (status == "missed")
    for status in ("entering", "open", "error"):            # sent, yet no signal: something is wrong
        assert R.strikes(DAY, at(10, 32), bare(status), own).answer.decision == R.WAIT


@pytest.mark.parametrize("status", ["newword", ""])
def test_a_status_it_doesnt_know_waits(status):
    day = main(status)
    assert R.strikes(DAY, at(14), day, signal()).answer.decision == R.WAIT
    assert not day.finished(at(14)) and day.unfilled(at(14)) is None


@pytest.mark.parametrize("bad", [
    {"session_date": "2027-01-19"}, {"right": "X"}, {"short_strike": None}, {"first_hour_low": "abc"},
    {"first_hour_low": 0}, {"first_hour_high": float("nan")}, {"first_hour_high": 400.0}, {"short_strike": 502.5}])
def test_a_signal_that_cannot_be_used_waits(bad):
    pick = R.strikes(DAY, at(10, 32), bare("open", signal=signal(**bad)))
    assert pick.answer.decision == R.WAIT and pick.strikes is None
    gone = signal()
    del gone["first_hour_high"]
    assert R.strikes(DAY, at(10, 32), bare("open", signal=gone)).answer.decision == R.WAIT


# --- its turn -----------------------------------------------------------------------------

def test_it_starts_when_main_is_done_or_at_1031():
    early = at(10, 30, 12)
    assert R.may_start(early, main("open"), start=START, xsp=None).go
    for row in (main("entering"), main("open", entry_working=True), main("open", unsettled=[{"id": "a"}]),
                main("pending"), bare(), bare(running=False), main("somethingnew")):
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

@pytest.mark.parametrize("day, unfilled", [
    (main("pending"), 3), (bare("pending"), None),                               # still to come: all, or not known
    (main("entering"), 3), (main("entering", entry_quantity=2), 3),              # nothing is recorded yet
    (main("open", entry_target=3, entry_quantity=1, entry_working=True), 2),
    (main("open", sized_qty=5, entry_target=3, entry_quantity=1, entry_working=True), 2),
    (main("open", entry_quantity=1, entry_working=True), 2),                     # no target: the size counts
    (main("open", entry_target=3, entry_quantity=3, entry_working=True), 0),
    (main("open", entry_target=3, entry_quantity=5, entry_working=True), 0),     # filled more than wanted
    (main("open", entry_quantity=1, unsettled=[{"id": "a"}]), 2),                # an order whose end isn't known
    (main("open", entry_quantity=1), 0),                                         # over, part filled: that's all
    (main("closed"), 0), (main("skipped"), 0), (main("missed"), 0),
    (main("entering", sized_qty=None), None), (main("entering", sized_qty=0), None),
    (main("open", entry_working=True, entry_target="3"), None),
    (main("open", entry_working=True, entry_target=3, entry_quantity="1"), None),
    (bare(), None), (bare(running=False), None)])
def test_what_main_may_still_need(day, unfilled):
    assert day.unfilled(at(10, 32)) == unfilled


def test_main_counts_in_full_when_nothing_keeps_its_day_up_to_date():
    part = dict(entry_target=3, entry_quantity=2, entry_working=True)
    assert main("open", True, **part).unfilled(START) == 1 and main("open", False, **part).unfilled(START) == 3
    assert main("open", False).unfilled(START) == 0                   # its entry had ended


@pytest.mark.parametrize("spreads", [1, 3, 10])
@pytest.mark.parametrize("unfilled", [0, 1, 3, 10])
def test_the_money_covers_both_to_the_cent(spreads, unfilled):
    need = 100.08 * (spreads + unfilled)                               # a $1 width, and the fees to open
    assert R.money(need, spreads, unfilled).go
    short = R.money(need - 0.01, spreads, unfilled)
    assert short.decision == R.WAIT and f"${need:,.2f}" in short.reason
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


def test_its_own_orders_and_fills_are_not_somebody_elses():
    mine = {**order(legs=MINE), "id": "a1", "client_order_id": "ours-7"}
    for ids in ({"a1"}, {"ours-7"}):
        assert R.account(MINE, {}, [mine], ids).go
        answer = R.account(MINE, {}, [mine, order(MINE[0])], ids)
        assert (answer.decision, answer.alert) == (R.WAIT, True) and "working order" in answer.reason
    assert R.account(MINE, {}, [mine], {"b2"}).decision == R.WAIT
    held = {MINE[0]: {"qty": -2}, MINE[1]: {"qty": 2}}
    assert R.account(MINE, held, [], (), {MINE[0]: -2, MINE[1]: 2}).go


@pytest.mark.parametrize("held", [
    {}, {MINE[0]: {"qty": -1}, MINE[1]: {"qty": 1}}, {MINE[0]: {"qty": -2}},
    {MINE[0]: {"qty": 2}, MINE[1]: {"qty": -2}}, {MINE[0]: {"qty": -3}, MINE[1]: {"qty": 2}}])
def test_a_position_that_differs_from_its_own_fills_waits_and_alerts(held):
    answer = R.account(MINE, held, [], (), {MINE[0]: -2, MINE[1]: 2})
    assert (answer.decision, answer.alert) == (R.WAIT, True) and "filled itself" in answer.reason


def test_a_lower_credit_needs_the_difference_and_mains_worst_loss():
    more = 0.02 * 100 * 3                                   # 3 left, from 0.12 to 0.10
    assert R.money_to_replace(206.16, more, 2).go           # 2 of main's not filled yet
    short = R.money_to_replace(206.15, more, 2)
    assert short.decision == R.WAIT and "$206.16" in short.reason
    assert R.money_to_replace(None, 0.0, 0).go              # the same credit or a better one
    assert R.money_to_replace(5.99, more, 0).decision == R.WAIT
    for power, unfilled in ((None, 2), (float("nan"), 2), (True, 2), (1e9, None)):
        assert R.money_to_replace(power, more, unfilled).decision == R.WAIT
    for bad in (-0.01, float("nan")):
        with pytest.raises(ValueError):
            R.money_to_replace(1e9, bad, 0)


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
    done = run_python(code)
    assert done.returncode == 0 and done.stdout.strip() == "[]", done.stdout + done.stderr
