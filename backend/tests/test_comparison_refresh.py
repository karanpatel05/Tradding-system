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
    assert h["spx_10w"]["paused"] == {"2026-12-22": {"was": 2.0, "now": 99.0}}
    assert h["spx_5w"]["days"]["2026-12-24"] == 2.0
    row = world.row("spx_10w")
    assert row["behind"] is True
    assert row["status_note"] == "Updates are paused: the result for Dec 22 changed and needs a check."
    said = capsys.readouterr()
    assert "2026-12-22 was 2.0, now 99.0" in said.out and "--accept spx_10w" in said.err


@pytest.mark.parametrize("later", [Missing("gone"), 2.0, httpx.ConnectError("down")])
def test_a_pause_stays_until_a_person_accepts_it(world, later):
    """The next night the changed day can't be checked, or looks right again: still paused."""
    world.run("2026-12-23")
    world.answers["spx_10w"]["2026-12-22"] = 99.0
    world.run("2026-12-23")
    world.answers["spx_10w"]["2026-12-22"] = later
    for _ in range(2):
        assert world.run() is True
        assert "2026-12-24" not in world.history()["spx_10w"]["days"]
        assert world.row("spx_10w")["status_note"].startswith("Updates are paused")


@pytest.mark.parametrize("found, kept", [(99.0, 99.0), (2.0, 2.0), (Missing("gone"), 99.0)])
def test_accepting_takes_the_new_result_and_resumes(world, found, kept):
    world.run("2026-12-23")
    world.answers["spx_10w"]["2026-12-22"] = 99.0
    world.run()
    world.answers["spx_10w"]["2026-12-22"] = found        # what the check finds at that moment
    assert world.run(accept="spx_10w") is True
    h = world.history()["spx_10w"]
    assert h["days"]["2026-12-22"] == kept and h["days"]["2026-12-24"] == 2.0 and "paused" not in h
    world.run()
    assert world.row("spx_10w")["status_note"] is None and world.row("spx_10w")["behind"] is False


def test_accept_that_cannot_reach_the_data_changes_nothing(world):
    world.run("2026-12-23")
    world.answers["spx_10w"]["2026-12-22"] = 99.0
    world.run()
    world.answers["spx_10w"]["2026-12-22"] = httpx.ConnectError("down")
    assert world.run(accept="spx_10w") is False
    h = world.history()["spx_10w"]
    assert h["paused"] and h["days"]["2026-12-22"] == 2.0


def test_a_day_that_cannot_be_checked_again_is_kept_but_said(world):
    world.run("2026-12-23")
    world.answers["qqq_1w"]["2026-12-22"] = Missing("no option price at 10:30")
    world.run()
    row = world.row("qqq_1w")
    assert world.history()["qqq_1w"]["days"]["2026-12-22"] == 2.0 and row["behind"] is False
    assert row["status_note"] == "The result for Dec 22 couldn't be checked again."
    # it stays said, and is still checked, long after it left the last five days
    late = dict(through="2026-12-31", now=datetime(2027, 1, 1, 12, tzinfo=ET))
    world.fly = fly_rows(**{f"2026-12-{d}": 1.0 for d in (28, 29, 30, 31)})
    world.run(**late)
    assert world.row("qqq_1w")["status_note"].startswith("The result for Dec 22")
    del world.answers["qqq_1w"]["2026-12-22"]
    world.run(**late)
    assert world.row("qqq_1w")["status_note"] is None


def test_an_accepted_unverified_day_is_settled_for_good(world):
    world.run("2026-12-23")
    world.answers["qqq_1w"]["2026-12-22"] = Missing("gone")
    world.run()
    world.run(accept="qqq_1w")
    world.run()
    assert world.row("qqq_1w")["status_note"] is None
    assert world.history()["qqq_1w"]["days"]["2026-12-22"] == 2.0


def test_a_revised_price_that_moves_the_strike_is_not_silent(world, monkeypatch):
    """The reviewer's case, with the real rule: a revised 10:29 bar flips the side, and the
    new strike never traded."""
    from scripts import comparison_rules as rules
    from tests.test_comparison_rules import Day, qqq_minutes, quotes

    def market(session, closed):
        spot = qqq_minutes(session, 603)
        for b in spot:
            if b["t"] == session.at(10, 29):
                b["c"] = closed
        return Day(session, spot, quotes(session, "QQQ", "P", 602, 601, (0.9, 0.5)))
    closed = {"2026-12-22": 602.6}
    monkeypatch.setitem(job.RULES, "qqq_1w", lambda s, m: rules.RULES["qqq_1w"](
        s, market(s, closed.get(s.day.isoformat(), 602.6))))
    world.run("2026-12-23")
    assert world.history()["qqq_1w"]["days"]["2026-12-22"] == 40.0
    closed["2026-12-22"] = 599.0
    world.run("2026-12-23")
    assert world.row("qqq_1w")["status_note"] == "The result for Dec 22 couldn't be checked again."


def test_the_seed_is_never_worked_out_again(world):
    world.run()
    world.run()
    assert min(day for _, day in world.calls) > SEED


def test_one_failure_never_blocks_the_rest_and_asks_for_a_retry(world, capsys):
    world.answers["spy_straddle"]["2026-12-24"] = httpx.ConnectError("https://secret.example/?key=abc")
    assert world.run() is False
    h = world.history()["spy_straddle"]
    assert "2026-12-24" not in {**h["days"], **h["missing"]} and h["days"]["2026-12-23"] == 2.0   # progress kept
    assert world.row("spy_straddle")["status_note"].startswith("The latest update didn't finish")
    assert world.row("spy_straddle")["behind"] is True and world.row("qqq_1w")["behind"] is False
    said = capsys.readouterr()
    assert "secret" not in said.out + said.err and "ConnectError" in said.err


def _status(code):
    request = httpx.Request("GET", "https://secret.example/?key=abc")
    return httpx.HTTPStatusError("https://secret.example", request=request, response=httpx.Response(code, request=request))


@pytest.mark.parametrize("fault", [TypeError("'<=' not supported"), _status(400), _status(403)])
def test_a_day_with_a_fault_of_its_own_never_blocks_the_days_after_it(world, fault, capsys):
    world.answers["spy_straddle"]["2026-12-22"] = fault
    assert world.run() is True                          # a quick retry wouldn't help
    h = world.history()["spy_straddle"]
    assert h["missing"] == {"2026-12-22": "its prices couldn't be read"} and h["days"]["2026-12-24"] == 2.0
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("code", [429, 500, 503])
def test_a_busy_server_is_tried_again(world, code):
    world.answers["spy_straddle"]["2026-12-24"] = _status(code)
    assert world.run() is False and world.history()["spy_straddle"]["missing"] == {}


def test_a_bad_xsp_file_only_holds_back_xsp(world, monkeypatch):
    def rule(session, market):
        market.xsp()
        return Result(1.0)
    monkeypatch.setitem(job.RULES, "xsp_1w", rule)

    def broken():
        raise ValueError("half a line")
    monkeypatch.setattr(job.xsp_data, "load_spot", broken)
    assert world.run() is False
    assert world.row("xsp_1w")["behind"] is True and world.history()["xsp_1w"]["missing"] == {}
    assert world.row("qqq_1w")["behind"] is False


def test_a_catch_up_stops_at_the_quiet_window_and_keeps_its_progress(world):
    times = iter([datetime(2026, 12, 28, 8, 29, tzinfo=ET)] * 5)
    stop = datetime(2026, 12, 28, 8, 30, tzinfo=ET)
    assert world.run(stop_at=stop, now_fn=lambda: next(times, stop)) is False
    days = {k: sorted(d for d in h["days"] if d > SEED) for k, h in world.history().items()}
    assert days["spy_straddle"] == DAYS and days["spx_put_10am"] == []
    assert len(world.calls) == 4                        # nothing was asked for after 08:30


def test_a_busy_lock_is_not_a_success(world):
    import fcntl
    with job._paths()[2].open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert world.run(accept="qqq_1w") is False


# --- the XSP iron fly, copied from its own job --------------------------------------------

def test_the_fly_is_copied_and_a_provisional_day_waits(world):
    world.fly = fly_rows()
    world.fly[-1]["settle_src"] = "IBKR settle-bar close"
    world.run()
    row = world.row("xsp_ironfly")
    assert row["checked_through"] == "2026-12-23" and row["behind"] is True
    assert row["status_note"] == "Waiting for the official settlement of Dec 24."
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
    changed = world.fly
    world.run()
    world.fly = fly_rows()                              # even if its file looks right again
    world.run()
    world.fly = changed
    after = world.history()["xsp_ironfly"]
    assert after.pop("paused") and after == before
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


def test_spx_bars_with_gaps_are_replaced_and_an_incomplete_newest_day_waits(tmp_path):
    first, last = (Session(datetime(2026, 12, d, h, tzinfo=ET)) for d, h in ((23, 16), (24, 13)))
    store = job.SpxStore(tmp_path / "spx.json")
    assert store.add(app_bars(first, skip=("11:00",)) + app_bars(last, skip=("11:00",)), [first, last], last.day)
    assert set(store.days) == {"2026-12-23"} and len(store.bars(first)) == 77
    assert not store.add(app_bars(first, skip=("11:00", "12:00")), [first], last.day)   # less is no better
    assert store.add(app_bars(first) + app_bars(last), [first, last], last.day)
    assert len(store.bars(first)) == 78 and len(store.bars(last)) == 42          # 09:30 to 13:00
    assert not store.add(app_bars(first) + app_bars(last), [first, last], last.day)
    store.save()
    assert job.SpxStore(tmp_path / "spx.json").days == store.days
    assert store.bars(last)[-1]["t"] == last.at(12, 55)


def test_the_app_being_down_only_holds_back_spx(world, monkeypatch):
    def rule(session, market):
        if not market.spx():
            raise Missing("no SPX bars")
        return Result(1.0)
    monkeypatch.setitem(job.RULES, "spx_10w", rule)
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


def test_a_note_can_be_changed_without_touching_a_result(world, capsys):
    world.run()
    before = world.history()
    assert job.main(["--set-note", "qqq_re_1w", " A new line. "]) == 0
    after = world.history()
    assert after["qqq_re_1w"]["about"].pop("note") == "A new line."
    before["qqq_re_1w"]["about"].pop("note")
    assert after == before and "It is now" in capsys.readouterr().out
    assert world.run() is True and world.row("qqq_re_1w")["note"] == "A new line."      # still a valid seed


def test_a_bad_note_changes_nothing(world):
    import fcntl
    before = job._paths()[0].read_bytes()
    assert job.main(["--set-note", "qqq_re_1w", "see /Users/someone/x.csv"]) == 1
    assert job.main(["--set-note", "nope", "text"]) == 1
    for text in ("x" * 301, "two\nlines", "a\x1b[31mcolour", "half a character \ud800"):
        assert job.main(["--set-note", "qqq_re_1w", text]) == 1
    with job._paths()[2].open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert job.main(["--set-note", "qqq_re_1w", "text"]) == 1
    assert job._paths()[0].read_bytes() == before


@pytest.mark.parametrize("other", [["--check"], ["--scheduled"], ["--accept", "qqq_1w"]])
@pytest.mark.parametrize("write", [["--set-note", "qqq_re_1w", "text"], ["--install-seed", "seed.json"]])
def test_a_command_that_writes_at_once_takes_no_other_option(world, write, other):
    before = job._paths()[0].read_bytes()
    with pytest.raises(SystemExit) as stop:
        job.main([*write, *other])
    assert stop.value.code == 2 and job._paths()[0].read_bytes() == before


def test_a_note_of_the_longest_length_and_an_empty_one_are_fine(world):
    assert job.main(["--set-note", "qqq_re_1w", "x" * 300]) == 0
    assert job.main(["--set-note", "qqq_re_1w", ""]) == 0
    assert world.history()["qqq_re_1w"]["about"]["note"] == ""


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
    job.run_on_schedule(lambda d, stop: ran.append((d.isoformat(), f"{clock.now:%H:%M}", stop and f"{stop:%H:%M}")) or True,
                        scheduled=scheduled, now_fn=clock, sleep_fn=clock.sleep)
    return ran


def test_a_morning_start_catches_up_then_publishes_after_the_close(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 6, 15), monkeypatch) == [("2026-12-22", "06:15", "08:30"), ("2026-12-23", "17:30", None)]


def test_a_half_day_publishes_at_half_past_two(monkeypatch):
    assert _schedule(Clock(2026, 12, 24, 9, 0), monkeypatch) == [("2026-12-24", "14:30", None)]


def test_nothing_runs_by_hand_in_market_hours(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 11, 0), monkeypatch, scheduled=False) == []


def test_a_weekend_start_catches_up_through_the_last_session(monkeypatch):
    assert _schedule(Clock(2026, 12, 26, 6, 15), monkeypatch) == [("2026-12-24", "06:15", None)]


def test_it_waits_for_the_xsp_job_but_not_for_ever(monkeypatch):
    assert _schedule(Clock(2026, 12, 23, 17, 30), monkeypatch, xsp="2026-12-22") == [("2026-12-23", "18:00", None)]


def test_without_a_calendar_nothing_runs(monkeypatch):
    monkeypatch.setattr(job.trading_calendar, "covered", lambda d: False)
    clock = Clock(2026, 12, 23, 11, 0)
    assert job.run_on_schedule(lambda d, stop: pytest.fail("ran"), scheduled=True, now_fn=clock, sleep_fn=clock.sleep) is False
    monkeypatch.setattr(job, "regular_session_close", lambda d: None)
    with pytest.raises(RuntimeError, match="calendar"):
        job.last_session(date(2026, 12, 23))


# --- the last step: QQQ range-edge's price record -----------------------------------------

@pytest.fixture
def evening(monkeypatch):
    """main() with the comparison and range-edge's report replaced; what happened, in order."""
    import sys
    import types

    class Evening:
        done, stop_at, fault = True, None, None
    e = Evening()
    e.log = []

    def update(alpaca, folder, through):
        e.log.append(("range-edge", folder.name, through.isoformat()))
        if e.fault:
            raise e.fault
        return "range-edge record: 1 days, 1 updated"
    report = types.ModuleType("scripts.range_edge_report")
    report.update = update
    monkeypatch.setitem(sys.modules, "scripts.range_edge_report", report)
    import scripts
    monkeypatch.setattr(scripts, "range_edge_report", report, raising=False)
    monkeypatch.setattr(job, "refresh", lambda day, **kw: e.log.append(("comparison", day.isoformat())) or e.done)
    monkeypatch.setattr(job, "run_on_schedule", lambda work, scheduled: work(date(2026, 12, 27), e.stop_at))
    monkeypatch.setenv(account_mode.ENV, "paper")
    e.sys = sys
    return e


def test_range_edge_comes_after_the_comparison_with_the_last_session(evening, capsys):
    assert job.main([]) == 0
    assert evening.log == [("comparison", "2026-12-27"), ("range-edge", "range_edge", "2026-12-24")]
    assert "1 updated" in capsys.readouterr().out


@pytest.mark.parametrize("done, code", [(True, 0), (False, 1)])
def test_its_failure_never_changes_the_jobs_result(evening, capsys, done, code):
    evening.done, evening.fault = done, httpx.ConnectError("https://secret.example/?key=abc")
    assert job.main([]) == code and len(evening.log) == 2
    said = capsys.readouterr()
    assert "ConnectError" in said.err and "secret" not in said.out + said.err


def test_a_missing_or_broken_report_file_is_only_logged(evening, monkeypatch, capsys):
    import scripts
    monkeypatch.delattr(scripts, "range_edge_report")
    monkeypatch.setitem(evening.sys.modules, "scripts.range_edge_report", None)      # import fails
    assert job.main([]) == 0
    assert "range-edge's record wasn't updated" in capsys.readouterr().err
    assert [name for name, *_ in evening.log] == ["comparison"]


@pytest.mark.parametrize("args", [["--check"], ["--accept", "qqq_1w"]])
def test_a_check_or_an_accept_leaves_range_edge_alone(evening, args):
    job.main(args)
    assert [name for name, *_ in evening.log] == ["comparison"]


def test_range_edge_waits_when_the_quiet_window_has_begun(evening):
    evening.stop_at = datetime(2020, 1, 2, 8, 30, tzinfo=ET)
    job.main([])
    assert [name for name, *_ in evening.log] == ["comparison"]
