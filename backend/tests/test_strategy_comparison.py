"""The Backtests tab's strategy comparison: statistics, validation, publishing, the route.

The fixture is the research dashboard's real daily results through 2026-12-21, without the
sources' script text and file paths."""
from __future__ import annotations

import copy
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.services import strategy_comparison as sc
from scripts import publish_strategy_comparison as publish

FIXTURE = Path(__file__).parent / "fixtures" / "strategy_comparison"
URL = "/api/research/strategy-comparison"
NOW = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)

# strategy: days, total, win %, max drawdown, return/drawdown, Sharpe
ACCEPTANCE = {
    "spy_straddle": ("729", "15561", "73.9", "-1171", "13.29", "2.84"),
    "xsp_ironfly": ("607", "2178", "63.6", "-5409", "0.40", "0.25"),
    "qqq_1w": ("720", "3799", "65.3", "-448", "8.48", "1.89"),
    "qqq_2w": ("720", "7711", "68.9", "-831", "9.28", "2.10"),
    "qqq_re_1w": ("719", "3246", "87.8", "-471", "6.89", "2.49"),
    "qqq_re_2w": ("720", "5695", "88.3", "-796", "7.15", "2.47"),
    "xsp_1w": ("679", "2161", "66.1", "-586", "3.69", "1.13"),
    "xsp_2w": ("683", "3589", "68.4", "-1414", "2.54", "1.03"),
    "spx_5w": ("695", "16284", "62.4", "-2874", "5.67", "1.58"),
    "spx_10w": ("696", "28131", "61.9", "-5880", "4.78", "1.39"),
    "spx_put_10am": ("697", "7388", "84.8", "-7259", "1.02", "0.65"),
}


@pytest.fixture(scope="module")
def sources():
    return tuple(json.loads((FIXTURE / f).read_text()) for f in ("daily_pnl.json", "strategies.json"))


@pytest.fixture
def daily(sources):
    return copy.deepcopy(sources[0])


@pytest.fixture
def strategies(sources):
    return copy.deepcopy(sources[1])


@pytest.fixture(scope="module")
def result(sources):
    return sc.comparison(sc.build_snapshot(*sources, now=NOW))


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(sc, "_cache", {"key": None, "value": None})
    return tmp_path / "cache"


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


# --- the acceptance numbers -------------------------------------------------------------

@pytest.mark.parametrize("key", ACCEPTANCE)
def test_the_scorecard_matches_the_reference(result, key):
    s = next(x for x in result["strategies"] if x["strategy"] == key)["stats"]
    assert (str(s["days"]), f"{s['total']:.0f}", f"{s['win_pct']:.1f}", f"{s['max_drawdown']:.0f}",
            f"{s['return_drawdown']:.2f}", f"{s['sharpe']:.2f}") == ACCEPTANCE[key]


def test_all_strategies_together_match_the_reference(result):
    everything = result["groups"]["All"]
    assert round(everything["total"]) == 95743 and len(everything["months"]) == 36
    assert everything["best_month"]["month"] == "2025-04"
    assert round(everything["best_month"]["total"]) == 12945
    assert everything["worst_month"]["month"] == "2024-06"
    assert round(everything["worst_month"]["total"]) == -5701


def test_every_total_adds_up_from_the_same_days(result):
    for u, group in result["groups"].items():
        members = [s for s in result["strategies"] if u in ("All", s["underlying"])]
        assert members
        assert math.isclose(group["total"], sum(s["stats"]["total"] for s in members), abs_tol=1e-6)
        for period in ("months", "years"):
            assert math.isclose(sum(group[period].values()), group["total"], abs_tol=1e-6)
            for label, value in group[period].items():
                assert math.isclose(value, sum(s[period].get(label, 0) for s in members), abs_tol=1e-6)
    for s in result["strategies"]:
        assert len(s["equity"]["dates"]) == len(s["equity"]["values"]) == s["stats"]["days"]
        assert s["equity"]["dates"] == sorted(s["equity"]["dates"])
        assert math.isclose(s["equity"]["values"][-1], s["stats"]["total"], abs_tol=1e-6)


def test_no_strategy_is_flagged_now(result):
    assert [s["flag"] for s in result["strategies"]] == [None] * 11


def test_the_retired_spy_iron_fly_is_dropped_from_the_source(sources, result):
    assert any(r["strategy"] == "spy_ironfly" for r in sources[0]["rows"])     # still in the files
    assert any(r["strategy"] == "spy_ironfly" for r in sources[1]["rows"])
    assert "spy_ironfly" not in json.dumps(result)
    assert {s["strategy"] for s in result["strategies"]} == set(ACCEPTANCE) == set(sc.STRATEGIES)


def test_an_earlier_snapshot_with_the_retired_strategy_is_still_served(cache, client, sources, monkeypatch):
    """The published file may still hold all twelve: the tab shows the other eleven."""
    with monkeypatch.context() as m:
        m.setattr(sc, "RETIRED", frozenset())
        m.setitem(sc.STRATEGIES, "spy_ironfly", "SPY")
        old = sc.build_snapshot(*sources, now=NOW)
    assert len(old["strategies"]) == 12 and "spy_ironfly" in old["daily"]
    sc.write_snapshot(old, cache)
    body = client.get(URL).json()
    assert body["status"] == "published" and len(body["strategies"]) == 11
    assert "spy_ironfly" not in json.dumps(body)


# --- the definitions, by hand -----------------------------------------------------------

def test_a_zero_day_is_no_win_and_ends_both_streaks():
    s = sc.stats([1, 1, 0, 1, -1, -1, 0, -1])
    assert (s["win_streak"], s["loss_streak"]) == (2, 2)
    assert s["win_pct"] == 100 * 3 / 8


def test_drawdown_counts_from_a_peak_of_zero():
    assert sc.max_drawdown(sc.equity([-5, -3, 10, -4])) == -8      # a losing start counts
    assert sc.max_drawdown(sc.equity([10, -4, -3, 20])) == -7


def test_sharpe_uses_the_sample_deviation_and_252_days():
    assert math.isclose(sc.stats([1, 2, 3])["sharpe"], 2 / 1 * math.sqrt(252))


def test_a_figure_that_cannot_be_worked_out_is_none_not_infinite():
    only_wins = sc.stats([5, 5, 5])
    assert only_wins["max_drawdown"] == 0
    assert only_wins["return_drawdown"] is None and only_wins["sharpe"] is None
    assert sc.stats([-2])["sharpe"] is None and sc.stats([-2])["return_drawdown"] == -1


def test_a_month_without_trades_is_absent_not_zero():
    assert sc._by_period([("2026-01-05", 1.0), ("2026-03-02", -1.0)], 7) == {"2026-01": 1.0, "2026-03": -1.0}


# --- validation -------------------------------------------------------------------------

@pytest.mark.parametrize("change, says", [
    ({"strategy": "spy_mystery"}, "unknown strategy"),
    ({"strategy": None}, "unknown strategy"),
    ({"date": "2026-02-30"}, "not a real date"),
    ({"date": "12/21/2026"}, "not a YYYY-MM-DD"),
    ({"date": None}, "not a YYYY-MM-DD"),
    ({"date": "2026-12-20"}, "weekend"),
    ({"date": "2027-01-04"}, "future"),
    ({"pnl": float("nan")}, "finite"),
    ({"pnl": float("inf")}, "finite"),
    ({"pnl": "12.5"}, "finite"),
    ({"pnl": None}, "finite"),
    ({"pnl": True}, "finite"),
])
def test_a_bad_daily_row_is_refused(daily, strategies, change, says):
    daily["rows"][5].update(change)
    with pytest.raises(sc.InvalidData, match=says):
        sc.build_snapshot(daily, strategies, now=NOW)


def test_a_duplicate_day_is_refused(daily, strategies):
    daily["rows"].append(dict(daily["rows"][0], pnl=1.0))
    with pytest.raises(sc.InvalidData, match="twice"):
        sc.build_snapshot(daily, strategies, now=NOW)


def test_a_strategy_with_no_days_or_no_description_is_refused(daily, strategies):
    fewer = {"rows": [r for r in daily["rows"] if r["strategy"] != "xsp_1w"]}
    with pytest.raises(sc.InvalidData, match="no days for xsp_1w"):
        sc.build_snapshot(fewer, strategies, now=NOW)
    strategies["rows"] = [r for r in strategies["rows"] if r["strategy"] != "xsp_1w"]
    with pytest.raises(sc.InvalidData, match="missing xsp_1w"):
        sc.build_snapshot(daily, strategies, now=NOW)


@pytest.mark.parametrize("change, says", [
    ({"strategy": "other"}, "unknown strategy"),
    ({"strategy": "xsp_1w"}, "listed twice"),
    ({"underlying": "QQQ"}, "should be on SPY"),
    ({"name": " "}, "has no name"),
    ({"fills": None}, "has no fills"),
    ({"note": "from /Users/someone/results"}, "file path"),
    ({"config": "see trades.csv"}, "file path"),
])
def test_a_bad_description_is_refused(daily, strategies, change, says):
    rows = strategies["rows"]
    rows.sort(key=lambda r: r["strategy"] != "xsp_1w")
    next(r for r in rows if r["strategy"] == "spy_straddle").update(change)
    with pytest.raises(sc.InvalidData, match=says):
        sc.build_snapshot(daily, strategies, now=NOW)


@pytest.mark.parametrize("payload", [None, [], {}, {"rows": []}, {"rows": "x"}, {"rows": [1]}])
def test_an_unexpected_file_shape_is_refused(daily, strategies, payload):
    with pytest.raises(sc.InvalidData):
        sc.build_snapshot(payload, strategies, now=NOW)
    with pytest.raises(sc.InvalidData):
        sc.build_snapshot(daily, payload, now=NOW)


def test_script_text_and_source_paths_never_reach_the_snapshot(daily, strategies):
    for payload in (daily, strategies):
        payload["meta"] = [{"label": "SECRET-META", "value": "/Users/someone/build.py"}]
    for r in strategies["rows"]:
        r["source_file"] = "/Users/someone/SECRET-SOURCE.csv"
    text = json.dumps(sc.build_snapshot(daily, strategies, now=NOW))
    assert not re.search(r"SECRET|/Users/|source_file|\"meta\"", text)


# --- publishing -------------------------------------------------------------------------

def _source(tmp_path, daily, strategies) -> Path:
    folder = tmp_path / "source"
    folder.mkdir(exist_ok=True)
    (folder / "daily_pnl.json").write_text(json.dumps(daily))
    (folder / "strategies.json").write_text(json.dumps(strategies))
    return folder


def test_publish_then_serve(tmp_path, cache, client, daily, strategies):
    source = _source(tmp_path, daily, strategies)
    before = {f.name: f.read_bytes() for f in source.iterdir()}
    assert publish.main([str(source), "--cache-dir", str(cache)]) == 0
    assert {f.name: f.read_bytes() for f in source.iterdir()} == before     # only read
    path = sc.snapshot_path(cache)
    assert [f.name for f in path.parent.iterdir()] == ["snapshot.json"]     # no temp file left
    assert os.stat(path).st_mode & 0o777 == 0o644
    body = client.get(URL).json()
    assert body["status"] == "published" and body["data_through"] == "2026-12-21"
    assert datetime.fromisoformat(body["published_at"]).tzinfo is not None
    assert len(body["strategies"]) == 11 and round(body["groups"]["All"]["total"]) == 95743


def test_a_failed_publish_keeps_the_old_snapshot(tmp_path, cache, client, daily, strategies, capsys):
    source = _source(tmp_path, daily, strategies)
    assert publish.main([str(source), "--cache-dir", str(cache)]) == 0
    old = sc.snapshot_path(cache).read_bytes()
    daily["rows"][0]["pnl"] = float("nan")
    _source(tmp_path, daily, strategies)
    assert publish.main([str(source), "--cache-dir", str(cache)]) == 1
    (source / "daily_pnl.json").write_text("{half a file")
    assert publish.main([str(source), "--cache-dir", str(cache)]) == 1
    (source / "daily_pnl.json").unlink()
    assert publish.main([str(source), "--cache-dir", str(cache)]) == 1
    assert "previous snapshot is unchanged" in capsys.readouterr().err
    assert sc.snapshot_path(cache).read_bytes() == old
    assert client.get(URL).json()["status"] == "published"


def test_a_crash_while_writing_keeps_the_old_snapshot(cache, sources, monkeypatch):
    snapshot = sc.build_snapshot(*sources, now=NOW)
    path = sc.write_snapshot(snapshot, cache)
    old = path.read_bytes()

    def fail(*a):
        raise OSError("disk full")
    monkeypatch.setattr(sc.os, "replace", fail)
    with pytest.raises(OSError):
        sc.write_snapshot({**snapshot, "data_through": "2026-12-22"}, cache)
    assert path.read_bytes() == old and len(list(path.parent.iterdir())) == 1


def test_check_writes_nothing(tmp_path, cache, daily, strategies):
    assert publish.main([str(_source(tmp_path, daily, strategies)), "--cache-dir", str(cache), "--check"]) == 0
    assert not cache.exists()


def test_a_new_snapshot_is_served_without_a_restart(cache, client, sources, strategies):
    sc.write_snapshot(sc.build_snapshot(*sources, now=NOW), cache)
    assert client.get(URL).json()["data_through"] == "2026-12-21"
    shorter = {"rows": [r for r in sources[0]["rows"] if r["date"] <= "2026-12-18"]}
    sc.write_snapshot(sc.build_snapshot(shorter, strategies, now=NOW), cache)
    assert client.get(URL).json()["data_through"] == "2026-12-18"


# --- the route --------------------------------------------------------------------------

def test_a_missing_snapshot_says_not_published(cache, client):
    reply = client.get(URL)
    assert reply.status_code == 200 and reply.json()["status"] == "not_published"


@pytest.mark.parametrize("text", ["", "{", "[]", "{}", '{"schema": 1}', '{"schema": 99}',
                                  '{"schema":1,"published_at":"2026-12-26T15:00:00+00:00","daily":{"x":[1]},"strategies":[]}',
                                  "[" * 200_000], ids=[f"case{n}" for n in range(8)])
def test_a_damaged_snapshot_is_a_state_not_a_500(cache, client, text):
    path = sc.snapshot_path(cache)
    path.parent.mkdir(parents=True)
    path.write_text(text)
    reply = client.get(URL)
    assert reply.status_code == 200 and reply.json()["status"] == "unreadable"
    assert str(cache) not in reply.text


def test_the_route_needs_a_login_and_refuses_the_script_tokens(cache, client, monkeypatch):
    from app.auth import session as auth
    monkeypatch.setattr(auth, "_SCRYPT_N", 2 ** 14)
    auth.set_password("a made up test password")
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers={"X-Monitor-Token": "x"}).status_code in (401, 403)
    assert client.get(URL, headers={"X-Refresher-Token": "x"}).status_code in (401, 403)
    login = client.post("/api/session/login", json={"password": "a made up test password"},
                        headers={"Origin": "http://testserver"})
    assert login.status_code == 204
    assert client.get(URL).json()["status"] == "not_published"


def test_no_script_token_is_allowed_on_the_route():
    from app.auth import session as auth
    assert URL not in str(auth.MONITOR_ROUTES)


def test_the_route_is_read_only(client):
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)(URL, headers={"Origin": "http://testserver"}).status_code == 405


# --- freshness --------------------------------------------------------------------------

def _fresh(strategies, key="qqq_1w", **fields):
    next(r for r in strategies["rows"] if r["strategy"] == key).update(fields)
    return strategies


def test_a_source_without_freshness_reads_as_unknown_never_current(cache, client, sources):
    sc.write_snapshot(sc.build_snapshot(*sources, now=NOW), cache)
    body = client.get(URL).json()
    assert body["expected_through"] is None and body["stale"] is None
    for s in body["strategies"]:
        assert (s["checked_through"], s["behind"], s["missing_days"], s["status_note"]) == (None,) * 4


def test_a_snapshot_written_before_these_fields_is_still_served(cache, client, sources):
    old = sc.build_snapshot(*sources, now=NOW)
    del old["expected_through"]
    for s in old["strategies"]:
        for field in ("checked_through", "missing_days", "status_note"):
            del s[field]
    sc.write_snapshot(old, cache)
    body = client.get(URL).json()
    assert body["status"] == "published" and body["stale"] is None


def test_freshness_survives_publishing_and_says_who_is_behind(cache, client, daily, strategies):
    daily["expected_through"] = "2026-12-24"
    _fresh(strategies, "qqq_1w", checked_through="2026-12-24", missing_days=["2026-12-22"],
           status_note="Dec 22 is left out: no price at the close.")
    _fresh(strategies, "xsp_1w", checked_through="2026-12-23", missing_days=[])
    sc.write_snapshot(sc.build_snapshot(daily, strategies, now=NOW), cache)
    rows = {s["strategy"]: s for s in client.get(URL).json()["strategies"]}
    assert rows["qqq_1w"]["behind"] is False and rows["qqq_1w"]["missing_days"] == ["2026-12-22"]
    assert rows["qqq_1w"]["status_note"].startswith("Dec 22")
    assert rows["xsp_1w"]["behind"] is True and rows["xsp_2w"]["behind"] is None


@pytest.mark.parametrize("fields, says", [
    ({"checked_through": "2026-12-25"}, "not a trading day"),                  # Christmas
    ({"checked_through": "2026-12-18"}, "before its last trade"),
    ({"checked_through": "2027-01-04"}, "future"),
    ({"missing_days": []}, "needs a list and a checked_through"),
    ({"checked_through": "2026-12-24", "missing_days": "2026-12-22"}, "needs a list"),
    ({"checked_through": "2026-12-24", "missing_days": ["2026-12-23", "2026-12-22"]}, "sorted"),
    ({"checked_through": "2026-12-24", "missing_days": ["2026-12-22", "2026-12-22"]}, "unique"),
    ({"checked_through": "2026-12-24", "missing_days": ["2026-12-24"]}, "before checked_through"),
    ({"checked_through": "2026-12-24", "missing_days": ["2026-12-21"]}, "a result and a gap"),
    ({"status_note": "see /Users/someone/x"}, "status_note"),
    ({"status_note": "x" * 161}, "status_note"),
    ({"status_note": " "}, "status_note"),
])
def test_bad_freshness_is_refused(daily, strategies, fields, says):
    with pytest.raises(sc.InvalidData, match=says):
        sc.build_snapshot(daily, _fresh(strategies, **fields), now=NOW)


@pytest.mark.parametrize("now, stale", [
    ((2026, 12, 26, 12, 0), False),        # the weekend after
    ((2026, 12, 28, 16, 30), False),       # Monday's close, before the job has had its time
    ((2026, 12, 28, 18, 59), False),
    ((2026, 12, 28, 19, 0), True),         # three hours after the close
])
def test_the_tab_is_stale_once_a_later_session_should_be_there(now, stale):
    from app.services.market import ET
    assert sc.is_stale("2026-12-24", datetime(*now, tzinfo=ET)) is stale


def test_stale_is_worked_out_on_every_read(cache, client, daily, strategies, monkeypatch):
    daily["expected_through"] = "2026-12-24"
    sc.write_snapshot(sc.build_snapshot(daily, strategies, now=NOW), cache)
    for answer in (False, True):
        monkeypatch.setattr(sc, "is_stale", lambda expected, answer=answer: answer)
        assert client.get(URL).json()["stale"] is answer


def test_a_calendar_fault_leaves_stale_unknown_and_the_tab_up(cache, client, daily, strategies, monkeypatch):
    daily["expected_through"] = "2026-12-24"
    sc.write_snapshot(sc.build_snapshot(daily, strategies, now=NOW), cache)

    def broken(expected):
        raise RuntimeError("no calendar")
    monkeypatch.setattr(sc, "is_stale", broken)
    reply = client.get(URL)
    assert reply.status_code == 200 and reply.json()["status"] == "published" and reply.json()["stale"] is None


def test_a_day_the_app_later_learns_was_closed_does_not_hide_the_tab(cache, client, daily, strategies):
    from app.services import trading_calendar
    daily["expected_through"] = "2026-12-24"
    _fresh(strategies, checked_through="2026-12-24", missing_days=["2026-12-23"])
    sc.write_snapshot(sc.build_snapshot(daily, strategies, now=NOW), cache)
    closed = datetime(2026, 12, 23).date()
    trading_calendar.set_alpaca_override(closed, None)
    try:
        assert client.get(URL).json()["status"] == "published"
        with pytest.raises(sc.InvalidData, match="not a trading day"):
            sc.build_snapshot(daily, strategies, now=NOW)
    finally:
        trading_calendar.clear_alpaca_override(closed)
