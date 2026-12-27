"""ADR-0029 section 3: only the live service opens trading.db or trading-live.db. Everything
else is refused before a database engine exists, however the file is named. Temp folders and
made-up files only."""
import os
import sqlite3

import pytest

from app import real_db
from app.engine import trader_lock
from app.real_db import UNREADABLE, real_database
from tests._subprocess import BACKEND, run_python

NAMES = ("trading.db", "trading-live.db")


# --- which addresses are real --------------------------------------------------------------
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("url", [
    "sqlite+aiosqlite:///./{}", "sqlite:////srv/app/backend/{}", "sqlite:///../backend//{}",
    "sqlite:///{}", "sqlite:////srv/x/../backend/{}/", "sqlite:///./{}?mode=ro",
    "sqlite:///file:{}?uri=true", "sqlite:///file:///srv/{}?mode=ro&uri=true",
    "sqlite:///file://localhost/srv/{}?uri=true", "SQLite+aiosqlite:///{}", "  sqlite:///{} "])
def test_both_real_databases_are_recognised(url, name):
    assert real_database(url.format(name)) == name
    assert real_database(url.format(name.upper())) == name
    assert real_database(url.format(name.replace(".", "%2E"))) == name


@pytest.mark.parametrize("name", NAMES)
def test_a_link_with_another_name_is_recognised(tmp_path, name):
    (tmp_path / "scratch.db").symlink_to(tmp_path / name)
    (tmp_path / "again.db").symlink_to(tmp_path / "scratch.db")
    assert real_database(f"sqlite:///{tmp_path}/scratch.db") == name
    assert real_database(f"sqlite:///{tmp_path}/again.db") == name


def test_a_relative_path_is_read_from_the_current_folder(tmp_path, monkeypatch):
    (tmp_path / "backend").mkdir()
    (tmp_path / "copy.db").symlink_to(tmp_path / "backend" / "trading-live.db")
    monkeypatch.chdir(tmp_path / "backend")
    assert real_database("sqlite:///../copy.db") == "trading-live.db"


@pytest.mark.parametrize("url", ["sqlite://host/trading", "sqlite:trading", "sqlite:/x.db",
                                 "sqlite+aiosqlite://user@h/x.db"])
def test_a_sqlite_address_that_cant_be_read_counts_as_real(url):
    assert real_database(url) == UNREADABLE


def test_a_link_that_leads_nowhere_counts_as_real_or_is_harmless(tmp_path):
    (tmp_path / "a.db").symlink_to(tmp_path / "b.db")
    (tmp_path / "b.db").symlink_to(tmp_path / "a.db")
    assert real_database(f"sqlite:///{tmp_path}/a.db") in (UNREADABLE, None)
    assert real_database("sqlite:///x\0.db") == UNREADABLE


def test_other_databases_are_fine(tmp_path):
    for url in (None, "", "sqlite://", "sqlite:///", "sqlite:///:memory:",
                "sqlite:///file::memory:?cache=shared&uri=true",
                "sqlite+aiosqlite:///./_t_x.db", f"sqlite+aiosqlite:///{tmp_path}/s.db",
                "sqlite:///copy-of-trading.db", "sqlite:///trading.db.bak",
                "postgresql+asyncpg://trading:x@db/trading.db"):
        assert real_database(url) is None, url


# --- the refusal ---------------------------------------------------------------------------
def _database(folder, name):
    """A database with a table, in the live service's journal mode."""
    path = folder / name
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.close()
    return path


def _files(folder):
    return {p.name: (p.stat().st_mtime_ns, p.stat().st_size, p.read_bytes())
            for p in folder.iterdir()}


REFUSED = ("REFUSED to open the real database ({}): this process is not the live service "
           "(TS_LIVE_SERVICE is not set). Nothing was opened or changed. Use a copy under "
           "another name.")
UVICORN = """
import sys, uvicorn
uvicorn.run("app.main:app", host="127.0.0.1", port=0, lifespan=sys.argv[1])
"""


@pytest.mark.parametrize("how", ["import app.db.base", "import app.main", "uvicorn on",
                                 "uvicorn off"])
@pytest.mark.parametrize("drop", [(), (trader_lock.OPT_OUT_ENV,)], ids=["lock off", "lock on"])
def test_a_process_without_the_flag_stops_before_it_touches_anything(tmp_path, how, drop):
    path = _database(tmp_path, "trading-live.db")
    before = _files(tmp_path)
    code, args = (UVICORN, [how.split()[1]]) if how.startswith("uvicorn") else (how, [])
    out = run_python(code, *args, drop=drop, DATABASE_URL=f"sqlite+aiosqlite:///{path}")
    assert out.returncode == 1
    assert out.stderr.splitlines()[-1] == REFUSED.format("trading-live.db")
    assert _files(tmp_path) == before                     # no -wal, -shm or lock file either


def test_disguised_names_are_refused_too(tmp_path):
    _database(tmp_path, "trading-live.db")
    (tmp_path / "copy.db").symlink_to(tmp_path / "trading-live.db")
    before = _files(tmp_path)
    for spelled in (f"{tmp_path}/Trading-Live.DB", f"{tmp_path}//trading-live.db/",
                    f"{tmp_path}/copy.db", os.path.relpath(tmp_path / "trading-live.db", BACKEND)):
        out = run_python("import app.db.base", DATABASE_URL=f"sqlite+aiosqlite:///{spelled}")
        assert out.returncode == 1 and "(trading-live.db)" in out.stderr, spelled
    assert _files(tmp_path) == before


@pytest.mark.parametrize("flag", ["", "0", "true"])
def test_only_the_launchers_flag_opens_it(tmp_path, flag):
    path = _database(tmp_path, "trading.db")
    out = run_python("import app.db.base", TS_LIVE_SERVICE=flag,
                     DATABASE_URL=f"sqlite+aiosqlite:///{path}")
    assert out.returncode == 1


@pytest.mark.parametrize("name", NAMES)
def test_the_live_service_opens_it_as_before(tmp_path, name):
    """run_live.sh's own way: the flag and an absolute path in the repo's backend folder."""
    path = _database(tmp_path, name)
    out = run_python("import asyncio, app.main\nfrom app.db import init_db\n"
                     "asyncio.run(init_db())\nprint('OPENED')",
                     TS_LIVE_SERVICE="1", DATABASE_URL=f"sqlite+aiosqlite:///{path}")
    assert out.stdout.strip().endswith("OPENED"), out.stderr
    assert sqlite3.connect(path).execute("SELECT count(*) FROM trades").fetchone() == (0,)


def test_a_copy_under_another_name_opens_without_the_flag(tmp_path):
    path = _database(tmp_path, "review-copy.db")
    out = run_python("import app.db.base; print('OK')", DATABASE_URL=f"sqlite+aiosqlite:///{path}")
    assert out.stdout.strip() == "OK", out.stderr


def test_an_address_in_the_settings_file_is_refused_but_not_for_a_script(tmp_path):
    env = tmp_path / "settings.env"
    env.write_text(f"DATABASE_URL=sqlite+aiosqlite:///{tmp_path}/trading.db\n")
    kw = {"drop": ("DATABASE_URL",), "APP_ENV_FILE": str(env)}
    out = run_python("import app.db.base", **kw)
    assert out.returncode == 1 and "(trading.db)" in out.stderr
    out = run_python("import scripts.refresh_qqq_backtest; print('OK')", **kw)
    assert out.stdout.strip() == "OK", out.stderr


def test_the_nightly_refresh_starts_with_no_address_and_no_flag():
    """The refresh LaunchAgent's own environment today: neither is set anywhere."""
    out = run_python("import os, scripts.refresh_qqq_backtest\nprint(os.environ['DATABASE_URL'])",
                     drop=("DATABASE_URL",))
    assert "trading-script-unused-" in out.stdout, out.stderr


def test_the_real_folder_is_refused_by_name_without_looking_inside(monkeypatch):
    """The actual paths, with every way to open a file failing."""
    import builtins

    def never(*a, **k):
        raise AssertionError("opened a file")
    monkeypatch.setattr(builtins, "open", never)
    monkeypatch.setattr(os, "open", never)
    monkeypatch.setattr(sqlite3, "connect", never)
    repo = "/Users/karanpatel/Tradding-system/backend"
    for name in NAMES:
        assert f"({name})" in real_db.refusal(f"sqlite+aiosqlite:///{repo}/{name}")


# --- what must keep working beside a real address ----------------------------------------------
def test_monitor_get_runs_with_a_real_address(tmp_path):
    """TRADING MONITOR's shell names the real database; its reader never opens one."""
    out = run_python("import sys, scripts.monitor_get\nprint('app.db.base' in sys.modules)",
                     DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/trading-live.db")
    assert out.stdout.strip() == "False", out.stderr


@pytest.mark.parametrize("script", [
    "refresh_qqq_backtest", "refresh_xsp_backtest", "refresh_comparison_backtest",
    "daily_backtest", "build_qqq_hold_snapshot", "qqq_backtest_days", "qqq_fee_migration",
    "publish_strategy_comparison", "xsp_full_bt", "fetch_xsp_alpaca_history",
    "run_xsp_fly_backtest", "copy_chart_history", "set_password", "install_monitor_token"])
def test_the_research_scripts_start_beside_a_real_address(tmp_path, script):
    """A real address in the shell or in backend/.env must not stop the nightly refresh."""
    out = run_python(f"import scripts.{script}\nprint('OK')",
                     DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/trading-live.db")
    assert out.stdout.strip().endswith("OK"), out.stderr
    assert not list(tmp_path.iterdir())


# --- the tests' own guard ------------------------------------------------------------------
@pytest.mark.parametrize("name", [*NAMES, "Trading-Live.db"])
def test_the_test_package_refuses_to_load(tmp_path, name):
    out = run_python("import tests", DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/{name}")
    assert out.returncode != 0 and f"against {name.lower()}" in out.stderr
    assert not list(tmp_path.iterdir())


def test_the_test_package_refuses_no_address_at_all():
    out = run_python("import tests", drop=("DATABASE_URL",))
    assert out.returncode != 0 and "the default database" in out.stderr
