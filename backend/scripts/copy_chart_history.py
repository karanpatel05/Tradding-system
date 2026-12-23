"""Copy the chart history (the minute archive) into a fresh live database, at the switch.

    cd backend && ../.venv/bin/python -m scripts.copy_chart_history \\
        --source "<the trading.db backup>" --dest "<trading-live.db>"            # dry run
    cd backend && ../.venv/bin/python -m scripts.copy_chart_history \\
        --source "<the trading.db backup>" --dest "<trading-live.db>" --copy     # copy

Copies exactly two tables, ``market_bars_1m`` and ``minute_archive_symbols``, with their
original schema (primary keys included). No trade history is ever copied, so the live
startup check still sees a fresh live database (tests/test_live_caps.py checks this).

* The source is opened **read-only** (``mode=ro``): the backup is never changed.
* The destination must be a new or empty live database. It is refused if any trading
  history table has a row, if it is stamped paper, or if either archive table already
  has rows.
* Run it with the service STOPPED, before the live database's first start (SYSTEM
  MAINTAINENCE, on the user's OK). The copy is one transaction; row counts are compared
  after it, and a mismatch rolls back.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

TABLES = ("minute_archive_symbols", "market_bars_1m")
# The same list as app.broker.account_mode._HISTORY_TABLES (rows there mean "not fresh");
# tests/test_live_caps.py fails if the two ever differ.
HISTORY = ("trades", "order_intents", "xsp_fly_sessions", "qqq_spread_sessions",
           "strategy_fee_actuals", "fund_snapshots", "option_positions")


def _ro_uri(path: Path) -> str:
    return f"file:{quote(str(path.resolve()))}?mode=ro"


def _tables(conn: sqlite3.Connection, schema: str = "main") -> set[str]:
    return {r[0] for r in conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table'")}


def _count(conn: sqlite3.Connection, schema: str, table: str) -> int:
    return conn.execute(f'SELECT COUNT(*) FROM {schema}."{table}"').fetchone()[0]


def check(source: Path, dest: Path) -> tuple[dict[str, int], list[str]]:
    """(source row counts, problems). Opens both read-only."""
    problems: list[str] = []
    if not source.is_file():
        return {}, [f"no source database at {source}"]
    src = sqlite3.connect(_ro_uri(source), uri=True)
    try:
        have = _tables(src)
        missing = [t for t in TABLES if t not in have]
        if missing:
            problems.append(f"the source has no {', '.join(missing)} table")
        counts = {t: _count(src, "main", t) for t in TABLES if t in have}
    finally:
        src.close()
    if dest.exists():
        dst = sqlite3.connect(_ro_uri(dest), uri=True)
        try:
            have = _tables(dst)
            for t in HISTORY:
                if t in have and dst.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone():
                    problems.append(f"the destination has trading history ({t}): it is not "
                                    "a fresh live database")
            if "app_meta" in have:
                stamp = dst.execute("SELECT value FROM app_meta WHERE key = 'mode'"
                                    ).fetchone()
                if stamp and stamp[0] != "live":
                    problems.append(f"the destination is stamped {stamp[0]!r}, not live")
            for t in TABLES:
                if t in have and _count(dst, "main", t):
                    problems.append(f"the destination's {t} already has rows")
        finally:
            dst.close()
    return counts, problems


def copy(source: Path, dest: Path) -> dict[str, int]:
    """Copy the two tables in one transaction; returns the copied row counts."""
    # URI filenames on, so the ATTACH below can open the source read-only (mode=ro)
    dst = sqlite3.connect(f"file:{quote(str(dest.resolve()))}", uri=True,
                          isolation_level=None)
    try:
        dst.execute("ATTACH DATABASE ? AS src", (_ro_uri(source),))
        dst.execute("BEGIN IMMEDIATE")
        try:
            have = _tables(dst)
            for t in TABLES:
                if t not in have:
                    sql = dst.execute("SELECT sql FROM src.sqlite_master WHERE type = 'table'"
                                      " AND name = ?", (t,)).fetchone()[0]
                    dst.execute(sql)                       # the original schema and keys
                    for (idx,) in dst.execute(
                            "SELECT sql FROM src.sqlite_master WHERE type = 'index' AND "
                            "tbl_name = ? AND sql IS NOT NULL", (t,)).fetchall():
                        dst.execute(idx)
                dst.execute(f'INSERT INTO main."{t}" SELECT * FROM src."{t}"')
            got = {t: _count(dst, "main", t) for t in TABLES}
            want = {t: _count(dst, "src", t) for t in TABLES}
            if got != want:
                raise RuntimeError(f"row counts differ after the copy: {got} != {want}")
            dst.execute("COMMIT")
        except BaseException:
            dst.execute("ROLLBACK")
            raise
        dst.execute("DETACH DATABASE src")
        return got
    finally:
        dst.close()


def hold_trader_lock(dest: Path) -> int | None:
    """Take the live service's own trader lock (<db>.trader.lock, as app.engine.trader_lock
    does). None when a running backend holds it: the copy is refused, and no backend can
    start on this database while the copy runs."""
    path = os.path.realpath(dest) + ".trader.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, type=Path, help="the trading.db backup")
    parser.add_argument("--dest", required=True, type=Path, help="the fresh trading-live.db")
    parser.add_argument("--copy", action="store_true", help="copy (else a dry run)")
    args = parser.parse_args(argv)
    if args.source.resolve() == args.dest.resolve():
        print("Refused: the source and the destination are the same file.", file=sys.stderr)
        return 2
    if not args.dest.parent.is_dir():
        print(f"Refused: no folder {args.dest.parent} for the destination.", file=sys.stderr)
        return 2
    # The lock first, so the destination can't change (or a backend start) between the
    # checks and the copy.
    lock = hold_trader_lock(args.dest)
    if lock is None:
        print("Refused: a backend is running on the destination database (its trader lock "
              "is held). Stop the service first.", file=sys.stderr)
        return 2
    try:
        counts, problems = check(args.source, args.dest)
        for p in problems:
            print(f"Refused: {p}.", file=sys.stderr)
        if problems:
            return 2
        print("Source rows: " + ", ".join(f"{t} {n}" for t, n in counts.items()))
        if not args.copy:
            print("Dry run: nothing copied (add --copy).")
            return 0
        got = copy(args.source, args.dest)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
    print("Copied: " + ", ".join(f"{t} {n}" for t, n in got.items()) + " (counts match).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
