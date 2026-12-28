"""Range-edge's strikes (ADR-0032 section 1)."""
import math

import pytest

from app.strategies.qqq_range_edge.rule import strikes


@pytest.mark.parametrize("right, high, low, main, want", [
    # right, first hour's high and low, main's short -> short, long, distance, moved
    ("P", 652.4, 650.3, 650, (648, 647, 0, 2)),       # same strikes: moves out by two
    ("P", 652.4, 649.7, 650, (648, 647, 1, 1)),       # one apart: main's long is its short
    ("P", 652.4, 648.2, 650, (648, 647, 2, 0)),       # two apart: as its own rule gives them
    ("P", 652.4, 645.9, 650, (645, 644, 5, 0)),
    ("C", 650.6, 648.1, 651, (653, 654, 0, 2)),
    ("C", 651.2, 648.1, 651, (653, 654, 1, 1)),
    ("C", 652.8, 648.1, 651, (653, 654, 2, 0)),
    ("C", 655.1, 648.1, 651, (656, 657, 5, 0)),
    # an exact whole dollar is its own strike
    ("P", 652.4, 647.0, 650, (647, 646, 3, 0)),
    ("C", 654.0, 648.1, 651, (654, 655, 3, 0)),
    # and stays so with the noise of a float
    ("P", 652.4, 647.0 - 1e-10, 650, (647, 646, 3, 0)),
    ("C", 654.0 + 1e-10, 648.1, 651, (654, 655, 3, 0))])
def test_the_strikes(right, high, low, main, want):
    s = strikes(right, high, low, main)
    assert (s.short, s.long, s.distance, s.moved) == want
    assert s.own_short == (math.floor(low + 1e-7) if right == "P" else math.ceil(high - 1e-7))


def test_it_never_shares_a_contract_with_main_and_moves_no_further_than_it_must():
    for right, out in (("P", -1), ("C", 1)):
        for cents in range(0, 1200):
            edge = 650 + out * cents / 100
            s = strikes(right, max(edge, 650), min(edge, 650), 650)
            assert not {s.short, s.long} & {650, 650 + out}
            # as the research rounds (scripts/comparison_rules._spread), on every cent
            assert s.own_short == (math.floor(edge) if right == "P" else math.ceil(edge))
            assert (s.long - s.short) == out and (s.short - 650) * out >= 2
            assert s.short == s.own_short if s.distance >= 2 else s.short == 650 + 2 * out


@pytest.mark.parametrize("args", [
    ("X", 652, 650, 650), ("P", 650, 652, 650), ("P", float("nan"), 650, 650),
    ("P", 652, 0, 650), ("P", 652, 650, 650.5), ("P", 652, 650, float("inf")), ("P", 2.5, 1.5, 2)])
def test_input_no_trading_day_can_give_is_refused(args):
    with pytest.raises(ValueError):
        strikes(*args)
