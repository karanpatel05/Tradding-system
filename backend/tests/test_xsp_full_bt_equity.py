"""The XSP full backtest's compounding account starts at $3,000 (user 2026-12-22):
display and analysis only. It sizes floor(equity / $3,000) flies (the live unit the
user chose, fund_allocation.UNIT_CAPITAL), at least 1 while equity covers the day's max
loss; a day it can't cover is skipped."""
from __future__ import annotations

from scripts import xsp_full_bt as bt


def _day(d, pnl, max_loss=620.0):
    return {"date": d, "status": "traded", "pnl": pnl, "max_loss": max_loss}


def test_the_account_starts_at_3000_by_default():
    assert bt.START_EQUITY == 3000.0 and bt.CAPITAL_PER_FLY == 3000.0
    eq = bt.equity_curve([_day("2026-01-02", 50.0)])
    assert eq["start"] == 3000.0 and eq["per"] == 3000.0 and eq["end"] == 3050.0
    assert eq["curve"][0]["flies"] == 1           # floor(3000/3000)


def test_below_one_flys_max_loss_the_day_is_skipped_not_traded():
    eq = bt.equity_curve([_day("2026-01-02", -2700.0, max_loss=2800.0),
                          _day("2026-01-05", 100.0, max_loss=620.0)])
    assert eq["curve"][0]["flies"] == 1 and eq["curve"][0]["equity"] == 300.0
    assert eq["curve"][1] == {"date": "2026-01-05", "flies": 0, "pnl": 0.0,
                              "equity": 300.0, "skipped": True}
    assert eq["equity_skipped_days"] == 1 and eq["first_equity_skip"] == "2026-01-05"
    assert eq["end"] == 300.0


def test_a_second_fly_only_from_6000():
    eq = bt.equity_curve([_day("2026-01-02", 2990.0), _day("2026-01-05", 10.0),
                          _day("2026-01-06", 10.0)])
    assert [c["flies"] for c in eq["curve"]] == [1, 1, 2]       # 5990 -> 1, 6000 -> 2


def test_the_cli_start_flag_defaults_to_3000():
    import argparse
    import inspect
    src = inspect.getsource(bt)
    assert '"--start-equity", type=float, default=START_EQUITY' in src
    assert "equity_curve(rows, start=a.start_equity)" in src
    assert isinstance(bt.START_EQUITY, float) and argparse


def test_the_report_text_uses_the_summarys_per_fly_not_a_literal():
    import inspect
    from scripts import xsp_full_bt_report as rep
    src = inspect.getsource(rep)
    assert "per $3,000" not in src and 'eq5.get("per")' in src
