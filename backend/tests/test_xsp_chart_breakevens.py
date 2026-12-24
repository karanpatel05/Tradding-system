"""XSP chart overlay hook (ADR-0028): chart_breakevens(session) returns the fly's two
breakevens, body -/+ net credit per share, on the XSP scale; nothing when there's no
opened fly."""
from __future__ import annotations

import pytest

from app.strategies.iron_fly.strategy import XspIronFlyStrategy

S = XspIronFlyStrategy()


def test_an_open_or_settled_fly_has_two_breakevens():
    sess = {"status": "open", "body_strike": 701.0, "net_credit": 4.37}
    assert S.chart_breakevens(sess) == [pytest.approx(696.63), pytest.approx(705.37)]
    assert S.chart_breakevens(dict(sess, status="settled")) == S.chart_breakevens(sess)


@pytest.mark.parametrize("sess", [
    None,                                                      # no session (cap 0)
    {"status": "waiting", "body_strike": None, "net_credit": None},
    {"status": "skipped"},
    {"status": "entering", "body_strike": 701.0, "net_credit": None},   # nothing filled
    {"status": "open", "body_strike": 701.0, "net_credit": 0.0},
])
def test_no_opened_fly_no_breakevens(sess):
    assert S.chart_breakevens(sess) == []


def test_the_overlay_is_on_the_xsp_scale_not_spx():
    """The user chose no SPX overlay and no x10 mapping: values are XSP strikes."""
    b = S.chart_breakevens({"body_strike": 690.0, "net_credit": 4.0})
    assert b == [686.0, 694.0] and all(600 < x < 800 for x in b)
