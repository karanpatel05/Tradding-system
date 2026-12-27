"""scripts/range_edge_report.py on made-up days."""
import json
from datetime import datetime, timedelta

import pytest

from app.strategies.qqq_range_edge.record import ET
from scripts import range_edge_report as rep


def day(d="2026-11-23", natural=0.04, usable=True, at="10:30:06", distance=3, moved=0, **extra):
    s = {"at": at, "edge": {"usable": usable, "natural": natural if usable else None},
         "main": {"usable": True, "natural": 0.22}}
    return {"day": d, "right": "P", "state": "done", "entry": [s],
            "strikes": {"short": 647, "long": 646, "distance": distance, "moved": moved},
            "main": {"short": 650, "long": 649}, **extra}


def options(symbols, start, end):
    """10:29 and 10:30 bars; 10:30 is the backtest's."""
    assert (start.strftime("%H:%M"), end.strftime("%H:%M")) == ("10:28", "10:32")
    price = {"647": 0.14, "646": 0.08, "650": 0.46, "649": 0.23}
    t = datetime(start.year, start.month, start.day, 10, 30, tzinfo=ET)
    return {s: [{"t": t - timedelta(minutes=1), "c": 9.0}, {"t": t, "c": price[s[-6:-3]]}] for s in symbols}


def test_the_shortfall_is_the_backtests_price_minus_the_natural():
    r = rep.row(day(), options)
    assert (r["backtest"], r["natural"], r["shortfall"], r["main_shortfall"]) == (0.06, 0.04, 0.02, 0.01)
    assert r["by_1031"] and not rep.row(day(at="10:31:05"), options)["by_1031"]
    none = rep.row(day(usable=False), options)
    assert none["natural"] is None and none["shortfall"] is None
    assert rep.row(day(), lambda *a: {})["shortfall"] is None


@pytest.mark.parametrize("natural, n, says", [
    ([0.04], 9, "Too early to judge: 9 of at least 10"), ([0.04], 10, "good"),
    ([0.04, 0.03], 10, "record 10 more"), ([0.03], 10, "record 10 more"),
    ([0.03, 0.02], 10, "not to switch it on")])
def test_the_verdict_uses_the_marks_set_beforehand(natural, n, says):
    rows = [rep.row(day(natural=natural[i % len(natural)]), options) for i in range(n)]
    assert says in rep.verdict(rep.summary(rows))


def test_the_report_counts_every_kind_of_day():
    text = rep.report([day(), day("2026-11-24", natural=0.01, distance=1, moved=1),
                       {"day": "2026-11-25", "state": "no signal"},
                       day("2026-11-27", state="error")], options)
    assert "Days with a signal: 3   without: 1" in text
    assert "Credit under 2 cents: 1 days   moved out: 1 days" in text
    assert "Ended early by an error: 2026-11-27" in text


def test_an_empty_folder_says_so_and_asks_nobody(tmp_path, capsys):
    (tmp_path / ".2026-11-23.json.tmp").write_text("{")
    (tmp_path / "2026-11-24.json").write_text("{half")
    assert rep.main([str(tmp_path)]) == 1 and "No day files" in capsys.readouterr().err


def test_it_uses_the_paper_keys_only(tmp_path, monkeypatch, capsys):
    from app.broker import account_mode
    (tmp_path / "2026-11-23.json").write_text(json.dumps(day()))
    monkeypatch.setattr(account_mode, "mode", lambda: account_mode.LIVE)
    assert rep.main([str(tmp_path)]) == 1 and "paper keys only" in capsys.readouterr().err
