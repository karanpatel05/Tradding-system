"""scripts/refresh_comparison_backtest.py: adding days, gaps, pauses, isolation, schedule.

No network: the rules are replaced with fixed answers, and Alpaca and the app with fakes."""
from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta

import httpx
import pytest

from app.broker import account_mode
from app.services import strategy_comparison as sc
from scripts import refresh_comparison_backtest as job
from scripts.comparison_rules import ET, Missing, Result, Session

SEED = "2026-12-21"
DAYS = ["2026-12-22", "2026-12-23", "2026-12-24"]
NOW = datetime(2026, 12, 28, 23, tzinfo=ET)
COLUMNS = ["date", "status", "kind", "reason", "settle_src", "pnl"]


def seed() -> dict:
    about = {"name": "N", "config": "C", "fills": "F", "note": ""}
    return {"schema": 1, "strategies": {
        k: {"about": dict(about), "seed_through": SEED, "days": {"2026-12-18": 5.0, SEED: 10.0},
            "no_trade": {}, "missing": {}} for k in sc.STRATEGIES}}


def installed(history):
    return {**history, "seed_sha1": job.seed_sha1(history["strategies"])}


def fly_rows(**extra):
    rows = {"2026-12-18": 5.0, SEED: 10.0, **{d: 1.0 for d in DAYS}, **extra}
    return [dict(zip(COLUMNS, [d, "traded", "", "", "official SPX/10", str(p)])) for d, p in sorted(rows.items())]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A cache folder with an installed seed; every rule earns $2 a day until told otherwise."""
    class World:
        answers = {k: {} for k in job.RULES}
        fly = fly_rows()
        calls = []

        def history(self):
            return json.loads((folder / "history.json").read_text())["strategies"]

        def served(self):
            return json.loads((folder / "snapshot.json").read_text())

        def row(self, key):
            return next(s for s in sc.comparison(sc._read(folder / "snapshot.json"))["strategies"]
                        if s["strategy"] == key)

        def run(self, through="2026-12-24", **kw):
            with (out / "xsp_full_backtest_days.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, COLUMNS)
                w.writeheader()
                w.writerows(self.fly)
            app = kw.pop("app", None) or httpx.Client(
                base_url="http://app", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"bars": []})))
            return job.refresh(date.fromisoformat(through), alpaca=None, app=app, now=kw.pop("now", NOW), **kw)

    w = World()
    w.answers, w.calls = {k: {} for k in job.RULES}, []

    def rule(key):
        def answer(session, market):
            w.calls.append((key, session.day.isoformat()))
            value = w.answers[key].get(session.day.isoformat(), 2.0)
            if isinstance(value, Exception):
                raise value
            return value if isinstance(value, Result) else Result(value)
        return answer
    monkeypatch.setattr(job, "RULES", {k: rule(k) for k in job.RULES})
    out = tmp_path / "xsp_full_bt"
    out.mkdir()
    monkeypatch.setattr(job.xsp_data, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(job.xsp_data, "OUT", out)
    monkeypatch.setattr(job.xsp_data, "load_spot", lambda: {})
    folder = tmp_path / "strategy_comparison"
    folder.mkdir()
    (folder / "history.json").write_text(json.dumps(installed(seed())))
    return w


def test_new_days_are_added_and_old_ones_stay(world):
    assert world.run() is True
    for h in world.history().values():
        assert list(h["days"])[:2] == ["2026-12-18", SEED] and h["days"][SEED] == 10.0
        assert [d for d in h["days"] if d > SEED] == DAYS
    assert world.served()["data_through"] == world.served()["expected_through"] == "2026-12-24"
    assert world.row("qqq_1w")["behind"] is False and world.row("qqq_1w")["status_note"] is None


def test_a_second_run_changes_nothing(world):
    world.run()
    first = world.served()
    world.run()
    assert world.served() == first


def test_check_writes_nothing(world):
    before = world.history()
    assert world.run(check=True) is True
    assert world.history() == before
    with pytest.raises(FileNotFoundError):
        world.served()


def test_a_missing_newest_day_leaves_the_strategy_behind_with_the_reason(world):
    world.answers["xsp_1w"]["2026-12-24"] = Missing("no price at the close")
    assert world.run() is True                       # nothing a quick retry would fix
    row = world.row("xsp_1w")
    assert (row["checked_through"], row["behind"], row["missing_days"]) == ("2026-12-23", True, [])
    assert row["status_note"] == "Dec 24 is left out: no price at the close."
    assert world.row("xsp_2w")["behind"] is False


def test_a_missing_middle_day_is_listed_then_filled_when_the_data_arrives(world):
    world.answers["xsp_1w"]["2026-12-22"] = Missing("no price")
    world.run()
    row = world.row("xsp_1w")
    assert (row["checked_through"], row["behind"], row["missing_days"]) == ("2026-12-24", False, ["2026-12-22"])
    assert "2026-12-22" not in world.history()["xsp_1w"]["days"]
    del world.answers["xsp_1w"]["2026-12-22"]
    world.run()
    assert world.row("xsp_1w")["missing_days"] == [] and world.history()["xsp_1w"]["days"]["2026-12-22"] == 2.0


def test_an_old_gap_is_neither_retried_nor_noted_for_ever(world):
    world.answers["xsp_1w"]["2026-12-22"] = Missing("no price")
    world.run()
    world.fly = fly_rows(**{"2026-12-28": 1.0, "2026-12-29": 1.0, "2026-12-30": 1.0, "2026-12-31": 1.0})
    world.calls.clear()
    world.run("2026-12-31", now=datetime(2027, 1, 1, 12, tzinfo=ET))
    assert ("xsp_1w", "2026-12-22") not in world.calls
    row = next(r for r in world.served()["strategies"] if r["strategy"] == "xsp_1w")
    assert row["missing_days"] == ["2026-12-22"] and row["status_note"] is None


def test_a_price_taken_from_spx_is_said_on_the_tab(world):
    world.answers["xsp_1w"]["2026-12-22"] = Result(7.0, note="09:30 open from SPX/10")
    world.run()
    row = world.row("xsp_1w")
    assert row["status_note"] == "Dec 22: 09:30 open from SPX/10." and row["missing_days"] == []
    assert world.history()["xsp_1w"]["days"]["2026-12-22"] == 7.0 and world.row("xsp_2w")["status_note"] is None


def test_a_no_trade_day_is_current_not_behind(world):
    world.answers["qqq_1w"]["2026-12-24"] = Result(None, "flat first hour")
    world.run()
    row = world.row("qqq_1w")
    assert row["checked_through"] == "2026-12-24" and row["behind"] is False and row["missing_days"] == []
    assert row["equity"]["dates"][-1] == "2026-12-23"


def test_a_changed_past_day_pauses_only_that_strategy(world, capsys):
    world.run("2026-12-23")
    world.answers["spx_10w"]["2026-12-22"] = 99.0
    assert world.run() is True
    h = world.history()
    assert h["spx_10w"]["days"]["2026-12-22"] == 2.0 and "2026-12-24" not in h["spx_10w"]["days"]
    assert h["spx_5w"]["days"]["2026-12-24"] == 2.0
    row = world.row("spx_10w")
    assert row["behind"] is True and row["status_note"].startswith("Updates are paused")
    said = capsys.readouterr()
    assert "2026-12-22 was 2.0, now 99.0" in said.out and "--accept spx_10w" in said.err
    world.run(accept="spx_10w")
    days = world.history()["spx_10w"]["days"]
    assert days["2026-12-22"] == 99.0 and days["2026-12-24"] == 2.0
    assert world.row("spx_10w")["status_note"] is None


def test_data_that_disappears_is_not_a_changed_result(world):
    world.run("2026-12-23")
    world.answers["qqq_1w"]["2026-12-22"] = Missing("gone")
    world.run()
    assert world.history()["qqq_1w"]["days"]["2026-12-22"] == 2.0 and world.row("qqq_1w")["behind"] is False


def test_the_seed_is_never_worked_out_again(world):
    world.run()
    world.run()
    assert min(day for _, day in world.calls) > SEED


def test_one_failure_never_blocks_the_rest_and_asks_for_a_retry(world, capsys):
    world.answers["spy_straddle"]["2026-12-24"] = httpx.ConnectError("https://secret.example/?key=abc")
    assert world.run() is False
    assert "2026-12-24" not in world.history()["spy_straddle"]["days"]
    assert world.row("spy_straddle")["behind"] is True and world.row("qqq_1w")["behind"] is False
    said = capsys.readouterr()
    assert "secret" not in said.out + said.err and "ConnectError" in said.err


# --- the XSP iron fly, copied from its own job --------------------------------------------

def test_the_fly_is_copied_and_a_provisional_day_waits(world):
    world.fly = fly_rows()
    world.fly[-1]["settle_src"] = "IBKR settle-bar close"
    world.run()
    row = world.row("xsp_ironfly")
    assert row["checked_through"] == "2026-12-23" and row["behind"] is True
    world.fly = fly_rows()
    world.run()
    assert world.row("xsp_ironfly")["checked_through"] == "2026-12-24"


@pytest.mark.parametrize("change", ["value", "removed", "filled"])
def test_any_change_to_the_flys_past_pauses_it(world, change):
    world.fly = {"value": fly_rows(**{"2026-12-18": 6.0}), "removed": fly_rows()[1:],
                 "filled": fly_rows(**{"2026-12-19": 3.0})}[change]
    if change == "filled":                              # 12-19 is a Saturday: use a real gap
        history = seed()
        history["strategies"]["xsp_ironfly"]["days"] = {"2026-12-17": 1.0, SEED: 10.0}
        history["strategies"]["xsp_ironfly"]["missing"] = {"2026-12-18": "no data"}
        job._paths()[0].write_text(json.dumps(installed(history)))
        world.fly = fly_rows(**{"2026-12-17": 1.0})
    before = world.history()["xsp_ironfly"]
    world.run()
    assert world.history()["xsp_ironfly"] == before
    assert world.row("xsp_ironfly")["status_note"].startswith("Updates are paused")
    world.run(accept="xsp_ironfly")
    assert world.row("xsp_ironfly")["status_note"] is None
    assert world.history()["xsp_ironfly"]["days"]["2026-12-24"] == 1.0


# --- SPX bars -----------------------------------------------------------------------------

def app_bars(session, skip=()):
    out, t = [], session.at(9, 30)
    while t < session.close + timedelta(minutes=30):             # the app also has a few late bars
        if f"{t:%H:%M}" not in skip:
            out.append({"time": int(t.timestamp() * 1000), "open": 1, "high": 2, "low": 0, "close": 1.5})
        t += timedelta(minutes=5)
    return out


def test_spx_bars_are_kept_once_and_an_incomplete_newest_day_waits(tmp_path):
    first, last = (Session(datetime(2026, 12, d, h, tzinfo=ET)) for d, h in ((23, 16), (24, 13)))
    store = job.SpxStore(tmp_path / "spx.json")
    assert store.add(app_bars(first, skip=("11:00",)) + app_bars(last, skip=("11:00",)), [first, last], last.day)
    assert set(store.days) == {"2026-12-23"} and len(store.bars(first)) == 77
    assert store.add(app_bars(first) + app_bars(last), [first, last], last.day)
    assert len(store.bars(first)) == 77 and len(store.bars(last)) == 42          # 09:30 to 13:00
    store.save()
    assert job.SpxStore(tmp_path / "spx.json").days == store.days
    assert store.bars(last)[-1]["t"] == last.at(12, 55)


def test_the_app_being_down_only_holds_back_spx(world):
    def rule(session, market):
        if not market.spx():
            raise Missing("no SPX bars")
        return Result(1.0)
    job.RULES["spx_10w"] = rule
    down = httpx.Client(base_url="http://app", transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert world.run(app=down) is False
    assert world.row("spx_10w")["behind"] is True and world.row("qqq_1w")["behind"] is False


# --- the seed, the keys and the schedule --------------------------------------------------

def test_no_seed_means_nothing_to_do(world):
    job._paths()[0].unlink()
    assert world.run() is True


def test_a_seed_is_checked_and_never_replaces_a_history(world, tmp_path):
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(seed()))
    assert job.install_seed(good) == 1                            # one is already there
    job._paths()[0].unlink()
    broken = seed()
    broken["strategies"]["qqq_1w"]["days"]["2026-12-20"] = 1.0    # a Sunday
    bad.write_text(json.dumps(broken))
    with pytest.raises(sc.InvalidData, match="weekend"):
        job.install_seed(bad)
    assert not job._paths()[0].exists()
    assert job.install_seed(good) == 0 and set(world.history()) == set(sc.STRATEGIES)


@pytest.mark.parametrize("edit", ["value", "removed", "added", "no fingerprint"])
def test_a_changed_seed_stops_the_job(world, capsys, edit):
    world.run()
    served, path = world.served(), job._paths()[0]
    history = json.loads(path.read_text())
    days = history["strategies"]["qqq_1w"]["days"]
    if edit == "value":
        days[SEED] = 11.0
    elif edit == "removed":
        del days["2026-12-18"]
    elif edit == "added":
        days["2026-12-17"] = 1.0
    else:
        del history["seed_sha1"]
    path.write_text(json.dumps(history))
    before = path.read_bytes()
    assert world.run() is False and "REFUSED" in capsys.readouterr().err
    assert path.read_bytes() == before and world.served() == served


def test_new_days_and_an_accepted_change_keep_the_fingerprint_valid(world):
    world.run("2026-12-23")
    world.fly = fly_rows(**{"2026-12-18": 6.0})                # inside the seed
    assert world.run(accept="xsp_ironfly") is True
    assert world.history()["xsp_ironfly"]["days"]["2026-12-18"] == 6.0
    assert world.run() is True and world.row("xsp_ironfly")["status_note"] is None


def test_it_refuses_to_run_with_the_live_account(monkeypatch, capsys):
    monkeypatch.setenv(account_mode.ENV, "live")
    monkeypatch.setattr(job, "refresh", lambda *a, **k: pytest.fail("ran in live mode"))
    assert job.main([]) == 1 and "paper keys only" in capsys.readouterr().err


class Clock:
    def __init__(self, *start):
        self.now, self.slept = datetime(*start, tzinfo=ET), 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.slept += seconds


def _schedule(clock, monkeypatch, scheduled=True, xsp="2027-12-31"):
    monkeypatch.setattr(job, "_xsp_published", lambda: xsp)
    ran = []
    job.run_on_schedule(lambda d: ran.append((d.isoformat(), f"{clock.now:%H:%M}")) or True,
                        scheduled=scheduled, now_fn=clock, sleep_fn=clock.sleep)
    return ran


def test_a_morning_start_catches_up_then_publishes_after_the_close(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 6, 15), monkeypatch) == [("2026-12-22", "06:15"), ("2026-12-23", "17:30")]


def test_a_half_day_publishes_at_half_past_two(monkeypatch):
    assert _schedule(Clock(2026, 12, 24, 9, 0), monkeypatch) == [("2026-12-24", "14:30")]


def test_nothing_runs_by_hand_in_market_hours(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 11, 0), monkeypatch, scheduled=False) == []


def test_a_weekend_start_catches_up_through_the_last_session(monkeypatch):
    assert _schedule(Clock(2026, 12, 26, 6, 15), monkeypatch) == [("2026-12-24", "06:15")]


def test_it_waits_for_the_xsp_job_but_not_for_ever(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 17, 30), monkeypatch, xsp="2026-12-22") == [("2026-12-23", "18:00")]
