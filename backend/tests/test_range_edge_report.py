"""scripts/range_edge_report.py on made-up days and prices."""
import json
from datetime import date, datetime

import httpx
import pytest

from scripts import range_edge_report as rep
from tests._subprocess import run_python

PRICE = {"647": 0.14, "646": 0.08, "650": 0.46, "649": 0.23}
THROUGH = date(2026, 11, 27)


def day(d="2026-11-23", natural=0.04, usable=True, at="10:30:06", distance=3, moved=0, **extra):
    s = {"at": at, "edge": {"usable": usable, "natural": natural if usable else None},
         "main": {"usable": True, "natural": 0.22}}
    return {"day": d, "right": "P", "state": "done", "entry": [s],
            "strikes": {"short": 647, "long": 646, "distance": distance, "moved": moved},
            "main": {"short": 650, "long": 649}, **extra}


class Alpaca:
    """Alpaca's option bars: 10:29 and 10:30; 10:30 is the backtest's."""

    def __init__(self, bad=None, silent=(), price=PRICE):
        self.asked, self.bad, self.silent, self.price = [], bad or {}, silent, price
        self.client = httpx.Client(base_url="https://data.alpaca.markets",
                                   transport=httpx.MockTransport(self._answer))

    def _answer(self, req):
        q = req.url.params
        start = datetime.fromisoformat(q["start"])
        self.asked.append(start.date().isoformat())
        assert req.method == "GET" and req.url.path == "/v1beta1/options/bars"
        assert (q["start"][11:16], q["end"][11:16], q["timeframe"]) == ("10:28", "10:32", "1Min")
        if (bad := self.bad.get(self.asked[-1])) == "no connection":
            raise httpx.ConnectError("no connection", request=req)
        if bad:
            return httpx.Response(bad)
        utc = f"{start:%Y-%m-%d}T15:"
        return httpx.Response(200, json={"next_page_token": None, "bars": {
            s: [{"t": utc + "29:00Z", "c": 9.0}, {"t": utc + "30:00Z", "c": self.price[s[-6:-3]]}]
            for s in q["symbols"].split(",") if s[-6:-3] not in self.silent}})


def put(folder, *days):
    for d in days:
        (folder / f"{d['day']}.json").write_text(json.dumps(d))


def files(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


# --- the evening job's call ------------------------------------------------------------------------
def test_update_adds_the_backtests_price_and_the_summary(tmp_path):
    put(tmp_path, day(), day("2026-11-24", natural=0.03), {"day": "2026-11-25", "state": "no signal"})
    before, a = files(tmp_path), Alpaca()
    assert rep.update(a.client, tmp_path, THROUGH) == "range-edge record: 2 days, 2 updated"
    assert a.asked == ["2026-11-23", "2026-11-24"]
    assert json.loads((tmp_path / "trades.json").read_text())["2026-11-23"] == {"edge": 0.06, "main": 0.23}
    assert json.loads((tmp_path / "summary.json").read_text()) == {
        "format": 1, "days": 2, "no_credit_days": 0, "shortfall": 0.025, "last_day": "2026-11-24"}
    after = files(tmp_path)
    assert {k: after[k] for k in before} == before                 # the app's files are only read
    assert set(after) - set(before) == {"trades.json", "summary.json"}        # nothing half-written


def test_a_second_run_asks_nothing_and_changes_nothing(tmp_path):
    put(tmp_path, day())
    rep.update(Alpaca().client, tmp_path, THROUGH)
    before, stamp, a = files(tmp_path), (tmp_path / "summary.json").stat().st_mtime_ns, Alpaca()
    assert rep.update(a.client, tmp_path, THROUGH) == "range-edge record: 1 days, 0 updated"
    assert a.asked == [] and files(tmp_path) == before
    assert (tmp_path / "summary.json").stat().st_mtime_ns == stamp


def test_a_missed_evening_catches_up_and_the_day_still_running_waits(tmp_path):
    put(tmp_path, day(), day("2026-11-24"), day("2026-11-27", state="started"))
    a = Alpaca()
    rep.update(a.client, tmp_path, date(2026, 11, 24))
    assert a.asked == ["2026-11-23", "2026-11-24"]
    assert json.loads((tmp_path / "summary.json").read_text())["last_day"] == "2026-11-24"


def test_a_day_that_fails_never_holds_up_the_others(tmp_path):
    put(tmp_path, day(), day("2026-11-24"), day("2026-11-25"))
    for _ in range(2):                      # every evening the same, and never lost
        with pytest.raises(httpx.HTTPStatusError, match="400"):
            rep.update(Alpaca({"2026-11-23": 400}).client, tmp_path, THROUGH)
        assert list(json.loads((tmp_path / "trades.json").read_text())) == ["2026-11-24", "2026-11-25"]
        s = json.loads((tmp_path / "summary.json").read_text())
        assert (s["days"], s["last_day"]) == (2, "2026-11-25")
    a = Alpaca()
    assert rep.update(a.client, tmp_path, THROUGH).endswith("3 days, 1 updated")
    assert a.asked == ["2026-11-23"]


def test_without_a_connection_it_stops_at_once_and_keeps_what_it_got(tmp_path):
    put(tmp_path, day(), day("2026-11-24"), day("2026-11-25"))
    a = Alpaca({"2026-11-24": "no connection"})
    with pytest.raises(httpx.ConnectError):
        rep.update(a.client, tmp_path, THROUGH)
    assert a.asked == ["2026-11-23", "2026-11-24"]            # not a time-out for every day
    assert list(json.loads((tmp_path / "trades.json").read_text())) == ["2026-11-23"]


@pytest.mark.parametrize("short, credit", [(0.08, 0.0), (0.07, None), (1.07, 0.99), (1.08, None)])
def test_prices_that_do_not_fit_together_are_no_price(tmp_path, short, credit):
    a = Alpaca(price={**PRICE, "647": short})                 # its long traded at 0.08
    assert rep.trade_credits(a.client, day()) == {"edge": credit, "main": 0.23}


def test_a_leg_that_never_traded_is_asked_for_a_week_and_then_left(tmp_path):
    put(tmp_path, day())
    for through, asks in ((date(2026, 11, 23), 1), (date(2026, 11, 30), 1), (date(2026, 12, 1), 0)):
        a = Alpaca(silent=("646",))
        rep.update(a.client, tmp_path, through)
        assert len(a.asked) == asks, through
    assert json.loads((tmp_path / "trades.json").read_text())["2026-11-23"] == {"edge": None, "main": 0.23}
    assert json.loads((tmp_path / "summary.json").read_text()) == {
        "format": 1, "days": 0, "no_credit_days": 0, "shortfall": None, "last_day": None}


def test_no_folder_or_no_days_is_quiet(tmp_path):
    a = Alpaca()
    assert rep.update(a.client, tmp_path / "none", THROUGH) == "range-edge record: no days yet"
    put(tmp_path, {"day": "2026-11-25", "state": "no signal"})
    assert rep.update(a.client, tmp_path, THROUGH) == "range-edge record: no days yet"
    assert a.asked == [] and not (tmp_path / "none").exists() and len(files(tmp_path)) == 1


def test_a_day_file_that_cannot_be_read_raises_after_the_others(tmp_path):
    (tmp_path / "2026-11-23.json").write_text("{half")
    with pytest.raises(ValueError):
        rep.update(Alpaca().client, tmp_path, THROUGH)
    put(tmp_path, day("2026-11-24"))
    with pytest.raises(ValueError):
        rep.update(Alpaca().client, tmp_path, THROUGH)
    assert json.loads((tmp_path / "summary.json").read_text())["last_day"] == "2026-11-24"


def test_importing_it_loads_no_part_of_the_app(tmp_path):
    out = run_python("import scripts.range_edge_report, sys; print([m for m in sys.modules if "
                     "m == 'app' or m.startswith('app.') or m == 'sqlalchemy'])")
    assert out.stdout.strip() == "[]", out.stderr[-500:]


# --- the numbers -----------------------------------------------------------------------------------
TRADED = {"2026-11-23": {"edge": 0.06, "main": 0.23}}


def test_the_shortfall_is_the_backtests_price_minus_the_natural():
    r = rep.row(day(), TRADED)
    assert (r["backtest"], r["natural"], r["shortfall"], r["main_shortfall"]) == (0.06, 0.04, 0.02, 0.01)
    assert r["by_1031"] and not rep.row(day(at="10:31:05"), TRADED)["by_1031"]
    none = rep.row(day(usable=False), TRADED)
    assert none["natural"] is None and none["shortfall"] is None
    assert rep.row(day(), {})["shortfall"] is None


@pytest.mark.parametrize("none", [0.0, -0.03])
def test_a_day_with_no_credit_to_take_is_counted_and_shown_never_dropped(tmp_path, capsys, none):
    """Live quotes that leave nothing for the seller are an answer; only absent, old or
    crossed quotes are missing."""
    put(tmp_path, day(natural=0.05), day("2026-11-24", natural=none), day("2026-11-25", usable=False))
    rep.update(Alpaca().client, tmp_path, THROUGH)
    assert json.loads((tmp_path / "summary.json").read_text()) == {
        "format": 1, "days": 1, "no_credit_days": 1, "shortfall": 0.01, "last_day": "2026-11-24"}
    rep.main([str(tmp_path)])
    text = capsys.readouterr().out
    assert "1.0c over 1 days, and 1 days with no credit to take" in text
    assert "at least 2 cents: 1 of 2 days with quotes" in text          # it counts against that aim
    assert rep.row(day(natural=0.01), TRADED)["shortfall"] == 0.05       # one cent is a credit


@pytest.mark.parametrize("natural, n, says", [
    ([0.04], 9, "Too early to judge: 9 of at least 10"), ([0.04], 10, "good"),
    ([0.04, 0.03], 10, "record 10 more"), ([0.03], 10, "record 10 more"),
    ([0.03, 0.02], 10, "not to switch it on")])
def test_the_verdict_uses_the_marks_set_beforehand(natural, n, says):
    rows = [rep.row(day(natural=natural[i % len(natural)]), TRADED) for i in range(n)]
    assert says in rep.verdict(rep.summary(rows))


def test_the_printed_report_counts_every_kind_of_day(tmp_path, capsys):
    put(tmp_path, day(), day("2026-11-24", natural=0.01, distance=1, moved=1),
        {"day": "2026-11-25", "state": "no signal"}, {**day("2026-11-27", state="error"), "entry": []})
    rep.update(Alpaca().client, tmp_path, THROUGH)
    assert rep.main([str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert "Days with a signal: 3   without: 1" in text
    assert "Average shortfall: 3.5c over 2 days, and 0 days with no credit to take" in text
    assert "Credit of at least 2 cents: 1 of 2 days with quotes" in text and "Moved out: 1 days" in text
    assert "Recorded, but without entry prices: 1 days" in text
    assert "Ended early by an error: 2026-11-27" in text


def test_an_empty_folder_says_so(tmp_path, capsys):
    assert rep.main([str(tmp_path)]) == 1 and "No day files" in capsys.readouterr().err
