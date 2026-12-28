"""scripts/range_edge_rollback.py: every refusal in ADR-0032, and a database it can't read."""
from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from scripts import range_edge_rollback as R
from tests._subprocess import run_python

TODAY = "2027-01-20"


def decide(status, days, trades, counts=False):
    return R.decide(status, days, trades, counts=counts)


def expiry(shares=0, **more):
    leg = {"symbol": "QQQ270120P00498000", "action": "SELL", "quantity": 1}
    return {"expiry": {"status": "confirmed", "shares": shares, "legs": {"short": leg}, **more}}


def day(status="settled", data=None, pnl: float | None = 12.0, on=TODAY):
    return on, status, json.dumps(data or {}), pnl


@pytest.mark.parametrize("status", [None, "idle", "stopped"])
def test_off_and_never_used_is_allowed(status):
    v = decide(status, [], [])
    assert v.allowed and not v.warnings and not v.steps and v.text().startswith("ALLOWED")


@pytest.mark.parametrize("days", [
    [day("skipped", pnl=None)], [day("missed", pnl=None)], [day("failed", pnl=None)], [day("pending", pnl=None)],
    [day("closed")], [day("settled", pnl=0.0)]])
def test_days_that_are_over_and_booked_are_allowed(days):
    assert decide("idle", days, [("QQQ270120P00498000", "closed")]).allowed


@pytest.mark.parametrize("counts", [False, True])
@pytest.mark.parametrize("status", ["scanning", "active", "newword", ""])
def test_switched_on_is_refused(status, counts):
    v = decide(status, [], [], counts)
    assert not v.allowed and v.steps == [R.SWITCH_OFF] and "switched on" in v.reasons[0]


@pytest.mark.parametrize("counts", [False, True])
@pytest.mark.parametrize("days", [[], [day("open")]])
def test_switched_off_while_it_holds_a_spread_only_has_to_finish(days, counts):
    v = decide("exiting", days, [], counts)
    assert not v.allowed and v.steps == [R.LET_IT_FINISH] and "switched off, but still finishes" in v.reasons[0]
    assert "Switch range-edge off" not in v.text() and "start it again" not in v.text()


@pytest.mark.parametrize("counts", [False, True])
def test_an_order_given_up_as_lost_is_a_warning(counts):
    """It may have filled although the day says "skipped". Never a refusal: the mark stays for good."""
    lost = {"lost": [{"ref": "x"}]}
    v = decide("idle", [day("skipped", lost, None)], [], counts)
    assert v.allowed and v.text().startswith("ALLOWED WITH A WARNING") and not v.steps
    [warning] = v.warnings
    assert TODAY in warning and "look in Alpaca first" in warning
    for state, data in (("skipped", {}), ("skipped", {"lost": []}), ("settled", lost)):     # booked: it is known
        assert not any("never confirmed" in w for w in decide("idle", [day(state, data)], [], counts).warnings)
    held = decide("idle", [day("open", lost)], [], counts)
    assert not held.allowed and any("never confirmed" in w for w in held.warnings)


@pytest.mark.parametrize("counts", [False, True])
@pytest.mark.parametrize("status", ["entering", "open", "closing", "expiry_pending", "error", "shares_open"])
def test_a_day_that_holds_something_is_refused(status, counts):
    v = decide("idle", [day(status)], [], counts)
    assert not v.allowed and v.steps[0] == R.LET_IT_FINISH and TODAY in v.reasons[0]
    assert "close it by hand in Alpaca's own app" in v.text()


@pytest.mark.parametrize("mark", R.UNFINISHED)
@pytest.mark.parametrize("status", ["pending", "closed", "settled", "skipped"])
def test_an_order_whose_end_isnt_known_is_refused_whatever_the_day_says(mark, status):
    v = decide("idle", [day(status, {mark: [{"id": "a"}]})], [])
    assert not v.allowed and v.steps == [R.LET_IT_FINISH]


def test_an_open_trade_record_is_refused():
    v = decide("idle", [day()], [("QQQ270120P00498000", "open"), ("QQQ270120P00497000", "closed")])
    assert not v.allowed and "1 open trade record" in v.reasons[0]


@pytest.mark.parametrize("counts", [False, True])
@pytest.mark.parametrize("status", ["closed", "settled"])
def test_a_day_without_a_booked_result_is_refused(status, counts):
    v = decide("idle", [day(status, pnl=None)], [], counts)
    assert not v.allowed and v.steps == [R.BOOK_IT]


@pytest.mark.parametrize("days, trades", [
    ([day("settled", expiry(shares=100))], []), ([day("settled", expiry(shares=-100))], []),
    ([day("shares_open", expiry(shares=100), None)], []), ([day("settled", expiry(stock_trade_id=7))], []),
    ([day("settled", expiry(stock_fills=[{"quantity": 100}]))], []), ([day()], [("QQQ", "closed")])])
def test_delivered_shares_are_refused_for_good_even_when_booked(days, trades):
    v = decide("idle", days, trades)
    assert not v.allowed and R.FORWARD in v.steps and "shares delivered" in " ".join(v.reasons)
    later = decide("idle", days, trades, counts=True)          # from part 2b on, only what is still held matters
    assert later.allowed is (days[0][1] != "shares_open") and R.FORWARD not in later.steps


def test_a_state_or_a_row_it_doesnt_know_is_refused():
    v = decide("idle", [day("newword")], [])
    assert not v.allowed and "doesn't know" in v.reasons[0]
    for raw in ("{half", "[1]", '"text"', '{"expiry": {"shares": "many"}}', '{"expiry": [1]}'):
        v = decide("idle", [(TODAY, "settled", raw, 1.0)], [])
        assert not v.allowed and v.steps == [R.CANT_READ], raw


def test_an_ordinary_expiry_is_allowed_with_a_warning_before_part_2b():
    days = [day("settled", expiry(), on=f"2027-01-{d}") for d in (20, 21, 22, 25)]
    v = decide("idle", days, [])
    said = v.text()
    assert v.allowed and said.startswith("ALLOWED WITH A WARNING")
    assert "on 4 days (2027-01-20, 2027-01-21, 2027-01-22 and 1 more)" in said and "nothing needs closing" in said
    assert "at every start" in said and "closed in Alpaca's own app" in said and "Emergency stop" not in said
    assert "sets the real fees" in said and "range-edge has" not in said
    later = decide("idle", days, [], counts=True)
    assert later.allowed and later.text().startswith("ALLOWED\n") and not later.warnings


def test_a_saved_share_is_warned_about_before_part_2a():
    v = R.decide("idle", [], [], 40.0, counts=False)
    assert v.allowed and "40% of the money" in v.text() and "Set range-edge's share to 0%" in v.text()
    assert not R.decide("idle", [], [], 40.0, counts=True).warnings
    assert not R.decide("idle", [], [], 0.0, counts=False).warnings


def test_a_spread_closed_by_hand_at_alpaca_and_booked_counts_like_an_expiry():
    """As ``store.book_hand_close`` saves it: the contracts stand in ``data.expiry``."""
    data = expiry(source="hand_close") | {"hand_close": {"qty": 1, "debit": 0.07}, "open_qty": 0}
    closed = [("QQQ270120P00498000", "closed"), ("QQQ270120P00497000", "closed")]
    v = decide("idle", [day("settled", data)], closed)
    assert v.allowed and v.text().startswith("ALLOWED WITH A WARNING") and "closed at Alpaca, on 1 days" in v.text()
    later = decide("idle", [day("settled", data)], closed, counts=True)
    assert later.allowed and not later.warnings


@pytest.mark.parametrize("counts", [False, True])
def test_a_spread_closed_by_hand_at_alpaca_and_only_marked_is_refused(counts):
    """As ``store.mark_hand_close`` saves it: an error day, no result, its trade records still open."""
    v = decide("idle", [day("error", {"hand_close_so_far": {"short": 1, "long": 0}}, None)],
               [("QQQ270120P00498000", "open"), ("QQQ270120P00497000", "open")], counts)
    assert not v.allowed and v.steps == [R.LET_IT_FINISH] and len(v.reasons) == 2


def test_every_reason_is_said_and_each_step_once():
    v = decide("active", [day("open"), day("settled", expiry(shares=100), None, on="2027-01-19")],
                 [("QQQ270120P00498000", "open")])
    assert len(v.reasons) == 5 and v.steps == [R.SWITCH_OFF, R.LET_IT_FINISH, R.BOOK_IT, R.FORWARD]
    assert v.text().startswith("REFUSED") and "What to do next:" in v.text()


# --- the database -------------------------------------------------------------------------

@pytest.fixture
def database(tmp_path):
    """The real tables, made by the app's own models."""
    from sqlalchemy import create_engine

    from app.db.models import Base
    path = tmp_path / "made up.db"                           # a space, as in a real folder
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()

    def write(sql, *args):
        with sqlite3.connect(path) as db:
            db.execute(sql, args)
        db.close()
    write("INSERT INTO strategy_state (key, name, ready, status, capital_allocation, contracts, tc_tickers, direction, "
          "updated_at) VALUES (?, 'x', 1, 'scanning', 0, 1, '[]', 'both', '2027-01-20')", R.MAIN)
    return path, write


def add_day(write, key, status, data, pnl):
    write("INSERT INTO qqq_spread_sessions (strategy_key, session_date, status, reason, data, realized_pnl, created_at, "
          "updated_at) VALUES (?, ?, ?, '', ?, ?, '2027-01-20', '2027-01-20')", key, TODAY, status, json.dumps(data), pnl)


def test_mains_own_open_day_doesnt_matter(database, capsys):
    path, write = database
    add_day(write, R.MAIN, "open", expiry(shares=100), None)
    assert R.main([str(path)]) == 0 and "ALLOWED" in capsys.readouterr().out


def test_a_real_table_with_a_held_day_is_refused(database, capsys):
    path, write = database
    add_day(write, R.KEY, "open", {}, None)
    before = path.read_bytes()
    assert R.main([str(path)]) == 1
    said = capsys.readouterr().out
    assert "REFUSED" in said and "What to do next" in said and path.read_bytes() == before


def test_a_locked_database_is_refused(database, monkeypatch):
    path, _ = database
    real = sqlite3.connect
    monkeypatch.setattr(R.sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0.05}))
    other = real(path, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        v = R.check(path)
    finally:
        other.close()
    assert not v.allowed and v.steps == [R.CANT_READ] and "locked" in v.reasons[0]


def test_a_file_that_isnt_the_trading_database_is_refused_and_never_created(tmp_path):
    missing, empty, text, other = (tmp_path / n for n in ("no.db", "empty.db", "text.db", "other.db"))
    empty.write_bytes(b"")
    text.write_text("not a database at all, just some words")
    with sqlite3.connect(other) as db:
        db.execute("CREATE TABLE strategy_state (key, status)")
    for path in (missing, empty, text, other, tmp_path):
        v = R.check(path)
        assert not v.allowed and v.steps == [R.CANT_READ], path
    assert not missing.exists() and empty.read_bytes() == b""


def test_a_database_without_the_main_strategy_is_refused(database):
    path, write = database
    write("DELETE FROM strategy_state")
    v = R.check(path)
    assert not v.allowed and "isn't a trading database" in v.reasons[0]


@pytest.mark.parametrize("table", ["qqq_spread_sessions", "trades", "strategy_state"])
def test_a_missing_table_is_refused(database, table):
    path, write = database
    write(f"DROP TABLE {table}")
    assert not R.check(path).allowed


def test_it_uses_no_part_of_the_app():
    tree = ast.parse(Path(R.__file__).read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not {n for n in names if n.split(".")[0] in ("app", "scripts")}
    done = run_python("import runpy, sys\nsys.argv = ['check', 'nowhere.db']\n"
                      "runpy.run_module('scripts.range_edge_rollback', run_name='__main__')")
    assert done.returncode == 1 and "REFUSED" in done.stdout and "Traceback" not in done.stderr


def test_it_knows_every_status_main_can_save():
    from app.strategies.qqq_range_edge import entry_rules
    assert entry_rules._SENT | entry_rules.NOT_SENT | {"pending"} == R.HOLDING | R.BOOKED | R.NOTHING_SENT


# --- the target version -------------------------------------------------------------------

LEDGER, COUNTS = R.COUNTS
STRATEGY, MANAGES = R.MANAGES


VERSIONS = [                                        # (tag, ledger.py, strategy.py)
    ("old", "x = 1\n", None),
    ("first", "x = 1\n", 'WHY = "Not finished"\n'),                      # Monday's: there, can't trade
    ("keys", f"from app.keys import QQQ_KEYS  # soon: {COUNTS}\n", None),  # part 2a
    ("off", "COUNTS_RANGE_EDGE_DAYS = False\n", None),
    ("inside", f"def f():\n    {COUNTS}\n", None),                        # a local name says nothing
    ("part2b", f"{COUNTS}   # tested\n", f"# {MANAGES}: phase 5\n"),      # and 3b: still refuses
    ("phase5", f"{COUNTS}\n", f"{MANAGES}\n")]
_MAKE = """
import json, subprocess, sys
from pathlib import Path
folder, files, versions = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
def git(*args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)
git("init", "-q")
for tag, *codes in versions:
    for file, code in zip(files, codes):
        if code is not None:
            (folder / file).parent.mkdir(parents=True, exist_ok=True)
            (folder / file).write_text(code)
    git("add", "-A"), git("commit", "-q", "--allow-empty", "-m", tag), git("tag", tag)
"""


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """A made-up repository, one tag for each kind of version."""
    folder = tmp_path_factory.mktemp("repo")
    made = run_python(_MAKE, str(folder), json.dumps([LEDGER, STRATEGY]), json.dumps(VERSIONS))
    assert made.returncode == 0, made.stderr
    return folder


@pytest.mark.parametrize("commit, kind, words", [
    ("phase5", "manages", "manages range-edge itself"), ("part2b", "counts", "still counts"),
    ("old", "older", "before part 2b"), ("first", "older", "before part 2b"), ("keys", "older", "before part 2b"),
    ("off", "older", "before part 2b"), ("inside", "older", "before part 2b"),
    (None, "older", "no target version"), ("", "older", "no target version"), ("nosuch", "older", "can't be read"),
    ("--output=x", "older", "can't be read"), ("phase5:other", "older", "can't be read")])
def test_the_target_is_older_unless_its_own_code_says_otherwise(repo, commit, kind, words):
    got, said = R.target_kind(commit, repo)
    assert got == kind and words in said


def test_without_git_the_target_is_older(repo, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert R.target_kind("phase5", repo)[0] == "older"


def test_the_target_decides_about_shares_long_since_sold(database, repo):
    path, write = database
    add_day(write, R.KEY, "settled", expiry(shares=100), 5.0)
    assert not R.check(path, "old", repo).allowed and not R.check(path, None, repo).allowed
    v = R.check(path, "part2b", repo)
    assert v.allowed and "still counts" in v.text() and not v.warnings


def test_only_a_version_that_manages_it_may_take_over_an_open_spread(database, repo, tmp_path):
    path, write = database
    add_day(write, R.KEY, "open", {"entry_working": True}, None)
    for commit in ("old", "first", "keys", "part2b", "nosuch", None):
        assert not R.check(path, commit, repo).allowed, commit
    v = R.check(path, "phase5", repo)
    assert v.allowed and v.text().startswith("ALLOWED\n") and "manages range-edge itself" in v.text()
    assert R.check(tmp_path / "unreadable.db", "phase5", repo).allowed        # it would change nothing
