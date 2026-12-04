"""Repair QQQ spread leg TradeRecords left in the "shrunk" shape by a partial close.

Before the fix in ``qqq_credit_spread.store.close_leg_trades``, a partial close (e.g.
Alpaca's 15:45 auto-liquidation of 49 of 51 spreads, then the app's own close of the
last 2) shrank each leg row to the open remainder and kept only the LAST tranche's exit
price. The closed row then showed quantity 2 and exit 0.83 while its P&L covered all
51 contracts. This script gives such rows the full quantity (the session's
``entry_quantity``) and the quantity-weighted exit across all tranches, computed from
the row's own booked P&L, so quantity x (entry - exit) x 100 equals that P&L again.
P&L, status and times are never changed.

A session qualifies only when, for both legs: the row is closed, carries P&L, and every
trade row for that leg's option symbol under the strategy adds up to LESS than
``entry_quantity`` (a day already split into separate records by hand, like 2026-12-03,
adds up to the full quantity and is left alone); and the two legs' P&L sums to the
session's ``realized_pnl``.

    python -m scripts.repair_qqq_trade_rows --db /path/to/trading.db            # dry run
    python -m scripts.repair_qqq_trade_rows --db ... --apply --backup out.json  # write
    python -m scripts.repair_qqq_trade_rows --db ... --revert out.json          # undo

``--apply`` writes the backup (old and new values of every row it changes) before
touching the database, then updates all rows in one transaction, each guarded on its id,
symbol, status, quantity, exit price and P&L; if any guard misses, nothing is written.
``--revert`` restores the backup's old values under the same kind of guard. The
database file must already exist; it is opened read-write without being created.
Stop the service, back up the database file, and get the user's OK before ``--apply``
on the live database.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

DEFAULT_KEY = "qqq_credit_spread"
PNL_TOLERANCE = 0.011


def blended_exit(side: str, entry: float, qty: float, pnl: float) -> float:
    """Same formula as ``qqq_credit_spread.store.blended_exit`` (kept here so the
    script never imports the app, whose import opens the configured database)."""
    sign = 1 if side == "sell" else -1
    return round(entry - sign * pnl / 100 / qty, 4)


def connect(db: str) -> sqlite3.Connection:
    path = Path(db)
    if not path.is_file():
        raise SystemExit(f"database not found: {db}")
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def plan(conn: sqlite3.Connection, key: str = DEFAULT_KEY) -> tuple[list[dict], list[str]]:
    """The row changes to make, and a note per session skipped (and why)."""
    changes, notes = [], []
    sessions = conn.execute(
        "SELECT id, session_date, status, data, realized_pnl FROM qqq_spread_sessions "
        "WHERE strategy_key = ? ORDER BY session_date", (key,)).fetchall()
    for sess in sessions:
        data = json.loads(sess["data"] or "{}")
        ids = data.get("trade_ids") or {}
        full = int(data.get("entry_quantity") or 0)
        day = sess["session_date"]
        if not ids or full < 1:
            continue
        rows = {}
        for side in ("sell", "buy"):
            tid = ids.get(side)
            row = conn.execute("SELECT * FROM trades WHERE id = ?", (tid,)).fetchone()
            if row is None or row["strategy_key"] != key or row["side"] != side:
                rows = None
                notes.append(f"{day}: {side} leg record {tid} missing or not this strategy's")
                break
            rows[side] = row
        if not rows:
            continue
        if any(int(r["quantity"] or 0) >= full for r in rows.values()):
            continue                                       # already full size
        if any(r["status"] != "closed" or r["pnl"] is None or not r["entry_price"]
               for r in rows.values()):
            notes.append(f"{day}: a leg is open or has no P&L/entry; left alone")
            continue
        totals = {side: conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM trades WHERE strategy_key = ? "
            "AND symbol = ? AND side = ?", (key, r["symbol"], side)).fetchone()[0]
            for side, r in rows.items()}
        if any(t >= full for t in totals.values()):
            notes.append(f"{day}: leg records already add up to {full}; left alone")
            continue
        leg_pnl = sum(r["pnl"] for r in rows.values())
        if sess["realized_pnl"] is None or abs(leg_pnl - sess["realized_pnl"]) > PNL_TOLERANCE:
            notes.append(f"{day}: legs' P&L {leg_pnl:.2f} != session {sess['realized_pnl']}; "
                         f"left alone")
            continue
        for side, r in rows.items():
            entry, pnl = r["entry_price"], r["pnl"]
            changes.append({
                "session_date": day, "id": r["id"], "symbol": r["symbol"], "side": side,
                "status": r["status"], "pnl": pnl, "entry_price": entry,
                "old": {"quantity": r["quantity"], "exit_price": r["exit_price"],
                        "return_pct": r["return_pct"]},
                "new": {"quantity": float(full),
                        "exit_price": blended_exit(side, entry, full, pnl),
                        "return_pct": round(pnl / (entry * full * 100), 6)},
            })
    return changes, notes


def _update(conn: sqlite3.Connection, changes: list[dict], frm: str, to: str) -> None:
    """Set every row from its ``frm`` values to its ``to`` values in one transaction;
    raise (writing nothing) if any row is not exactly in its ``frm`` state."""
    with conn:                                             # commit, or roll back on raise
        for c in changes:
            a, b = c[frm], c[to]
            cur = conn.execute(
                "UPDATE trades SET quantity = ?, exit_price = ?, return_pct = ? "
                "WHERE id = ? AND symbol = ? AND side = ? AND status = ? AND pnl = ? "
                "AND quantity = ? AND exit_price IS ?",
                (b["quantity"], b["exit_price"], b["return_pct"], c["id"], c["symbol"],
                 c["side"], c["status"], c["pnl"], a["quantity"], a["exit_price"]))
            if cur.rowcount != 1:
                raise RuntimeError(f"trade {c['id']} ({c['symbol']}) is not in the expected "
                                   f"state; nothing was written")


def apply(conn: sqlite3.Connection, changes: list[dict], backup: str) -> None:
    Path(backup).write_text(json.dumps({"changes": changes}, indent=2))
    _update(conn, changes, "old", "new")


def revert(conn: sqlite3.Connection, backup: str) -> list[dict]:
    changes = json.loads(Path(backup).read_text())["changes"]
    _update(conn, changes, "new", "old")
    return changes


def _show(changes: list[dict]) -> None:
    for c in changes:
        o, n = c["old"], c["new"]
        print(f"{c['session_date']} trade {c['id']} {c['symbol']} {c['side']}: "
              f"qty {o['quantity']:g} -> {n['quantity']:g}, exit {o['exit_price']} -> "
              f"{n['exit_price']}, return {o['return_pct']} -> {n['return_pct']} "
              f"(P&L {c['pnl']:+,.2f} unchanged)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="path to the SQLite database file")
    ap.add_argument("--key", default=DEFAULT_KEY, help="strategy key")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write the changes")
    mode.add_argument("--revert", metavar="BACKUP", help="restore a backup's old values")
    ap.add_argument("--backup", help="JSON file for the old/new values (needed by --apply)")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    try:
        if args.revert:
            _show(revert(conn, args.revert))
            print("reverted")
            return 0
        changes, notes = plan(conn, args.key)
        for n in notes:
            print("skip", n)
        _show(changes)
        if not changes:
            print("nothing to repair")
            return 0
        if not args.apply:
            print("dry run: nothing written (use --apply --backup FILE)")
            return 0
        if not args.backup:
            ap.error("--apply needs --backup FILE")
        if Path(args.backup).exists():
            ap.error(f"backup {args.backup} already exists; pick a new file")
        apply(conn, changes, args.backup)
        print(f"applied {len(changes)} row(s); backup in {args.backup}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
