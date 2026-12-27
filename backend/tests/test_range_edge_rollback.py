"""scripts/range_edge_rollback.py: every refusal in ADR-0032, and a database it can't read."""
from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import range_edge_rollback as R

TODAY = "2027-01-20"


def expiry(shares=0, **more):
    leg = {"symbol": "QQQ270120P00498000", "action": "SELL", "quantity": 1}
    return {"expiry": {"status": "confirmed", "shares": shares, "legs": {"short": leg}, **more}}


def day(status="settled", data=None, pnl: float | None = 12.0, on=TODAY):
    return on, status, json.dumps(data or {}), pnl


@pytest.mark.parametrize("status", [None, "idle", "stopped"])
def test_off_and_never_used_is_allowed(status):
    v = R.decide(status, [], [])
    assert v.allowed and not v.warnings and not v.steps and v.text().startswith("ALLOWED")


@pytest.mark.parametrize("days", [
    [day("skipped", pnl=None)], [day("missed", pnl=None)], [day("failed", pnl=None)], [day("pending", pnl=None)],
    [day("closed")], [day("settled", pnl=0.0)]])
def test_days_that_are_over_and_booked_are_allowed(days):
    assert R.decide("idle", days, [("QQQ270120P00498000", "closed")]).allowed


@pytest.mark.parametrize("status", ["scanning", "active", "exiting", "newword", ""])
def test_switched_on_is_refused(status):
    v = R.decide(status, [], [])
    assert not v.allowed and v.steps == [R.SWITCH_OFF] and "switched on" in v.reasons[0]


@pytest.mark.parametrize("status", ["entering", "open", "closing", "expiry_pending", "error"])
def test_a_day_that_holds_something_is_refused(status):
    v = R.decide("idle", [day(status)], [])
    assert not v.allowed and v.steps == [R.LET_IT_FINISH] and TODAY in v.reasons[0]
    assert "close it by hand in Alpaca's own app" in v.text()


@pytest.mark.parametrize("mark", R.UNFINISHED)
@pytest.mark.parametrize("status", ["pending", "closed", "settled", "skipped"])
def test_an_order_whose_end_isnt_known_is_refused_whatever_the_day_says(mark, status):
    v = R.decide("idle", [day(status, {mark: [{"id": "a"}]})], [])
    assert not v.allowed and v.steps == [R.LET_IT_FINISH]


def test_an_open_trade_record_is_refused():
    v = R.decide("idle", [day()], [("QQQ270120P00498000", "open"), ("QQQ270120P00497000", "closed")])
    assert not v.allowed and "1 open trade record" in v.reasons[0]


@pytest.mark.parametrize("status", ["closed", "settled"])
def test_a_day_without_a_booked_result_is_refused(status):
    v = R.decide("idle", [day(status, pnl=None)], [])
    assert not v.allowed and v.steps == [R.BOOK_IT]


@pytest.mark.parametrize("days, trades", [
    ([day("settled", expiry(shares=100))], []), ([day("settled", expiry(shares=-100))], []),
    ([day("shares_open", expiry(shares=100), None)], []), ([day("settled", expiry(stock_trade_id=7))], []),
    ([day("settled", expiry(stock_fills=[{"quantity": 100}]))], []), ([day()], [("QQQ", "closed")])])
def test_delivered_shares_are_refused_for_good_even_when_booked(days, trades):
    v = R.decide("idle", days, trades)
    assert not v.allowed and R.FORWARD in v.steps and "shares delivered" in " ".join(v.reasons)


def test_a_state_or_a_row_it_doesnt_know_is_refused():
    v = R.decide("idle", [day("newword")], [])
    assert not v.allowed and "doesn't know" in v.reasons[0]
    for raw in ("{half", "[1]", '"text"', '{"expiry": {"shares": "many"}}', '{"expiry": [1]}'):
        v = R.decide("idle", [(TODAY, "settled", raw, 1.0)], [])
        assert not v.allowed and v.steps == [R.CANT_READ], raw


def test_an_ordinary_expiry_is_allowed_with_a_warning():
    """An older version's ledger retires expired contracts only with main's rows."""
    v = R.decide("idle", [day("settled", expiry(), on=f"2027-01-{d}") for d in (20, 21, 22, 25)], [])
    assert v.allowed and "on 4 days" in v.warnings[0] and "and 1 more" in v.warnings[0]
    assert "Know this first" in v.text() and "nothing needs closing" in v.text()


def test_every_reason_is_said_and_each_step_once():
    v = R.decide("active", [day("open"), day("settled", expiry(shares=100), None, on="2027-01-19")],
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
    done = subprocess.run([sys.executable, "-m", "scripts.range_edge_rollback", "nowhere.db"], text=True,
                          cwd=Path(R.__file__).resolve().parents[1], capture_output=True)
    assert done.returncode == 1 and "REFUSED" in done.stdout and "Traceback" not in done.stderr


def test_it_knows_every_status_main_can_save():
    from app.strategies.qqq_range_edge import entry_rules
    assert entry_rules._SENT | entry_rules._NOT_SENT | {"pending"} == R.HOLDING | R.BOOKED | R.NOTHING_SENT
