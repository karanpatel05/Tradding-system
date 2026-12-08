"""Repair QQQ spread leg TradeRecords left in the "shrunk" shape by a partial close.

Before the fix in ``qqq_credit_spread.store.close_leg_trades``, a partial close (e.g.
Alpaca's 15:45 auto-liquidation of 49 of 51 spreads, then the app's own close of the
last 2) shrank each leg row to the open remainder and kept only the LAST tranche's exit
price. The closed row then showed quantity 2 and exit 0.83 while its P&L covered all
51 contracts. This script gives such rows the full quantity (the session's
``entry_quantity``) and the quantity-weighted exit across all tranches, computed from
the row's own booked P&L, so quantity x (entry - exit) x 100 equals that P&L again.
P&L, status and times are never changed.

A session qualifies only with evidence for the restored quantity, for both legs:
the leg row is closed with a known exit price (zero counts; NULL means the final fill
was never priced, e.g. closed outside the app, so no exit can be blended) and booked
P&L; it is the ONLY trade row for its option symbol and side under the strategy (a day
split into several records, like 2026-12-03, is ambiguous and left alone); the
session's entry order filled exactly ``entry_quantity``; its recorded tranches (Alpaca's
liquidation quantity plus the app's close fills) add up to exactly ``entry_quantity``;
and the two legs' P&L sums to the session's ``realized_pnl``. Anything else is skipped
with a note.

    python -m scripts.repair_qqq_trade_rows --db /path/to/trading.db            # dry run
    python -m scripts.repair_qqq_trade_rows --db ... --apply --backup out.json  # write
    python -m scripts.repair_qqq_trade_rows --db ... --revert out.json          # undo

``--apply`` writes the backup (old and new values of every row it changes) before
touching the database, then updates all rows in one transaction, each guarded on the
row's full relevant state (id, strategy, symbol, side, status, entry price, P&L, exit
time, quantity, exit price and return); if any guard misses, nothing is written.
``--revert`` restores the backup's old values under the same guard on the new values,
so a row changed since the repair is never overwritten. The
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


GUARDED = ("strategy_key", "symbol", "side", "status", "entry_price", "pnl", "exit_time")
CHANGED = ("quantity", "exit_price", "return_pct")


def _evidence(data: dict, full: int) -> str | None:
    """Why the session's own records don't prove the legs were ``full`` contracts
    closed in tranches, or None when they do."""
    entry = data.get("entry_order") or {}
    if int(entry.get("filled") or 0) != full:
        return f"entry order filled {entry.get('filled')}, not {full}"
    liq = int((data.get("broker_liquidation") or {}).get("qty") or 0)
    app = sum(int(c.get("filled") or 0) for c in data.get("closes") or [])
    if liq + app != full:
        return f"recorded tranches add up to {liq + app} ({liq} Alpaca + {app} app), not {full}"
    return None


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
        if all(int(r["quantity"] or 0) >= full for r in rows.values()):
            continue                                       # already full size
        why = None
        for side, r in rows.items():
            if r["status"] != "closed" or r["pnl"] is None:
                why = f"{side} leg is open or has no P&L"
            elif r["exit_price"] is None:
                why = f"{side} leg's final fill has no price (closed unpriced)"
            elif r["entry_price"] is None or r["entry_price"] <= 0:
                why = f"{side} leg has no entry price"
            elif not 0 < int(r["quantity"] or 0) < full:
                why = f"{side} leg quantity {r['quantity']} is not a remainder of {full}"
            else:
                others = conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE strategy_key = ? AND symbol = ? "
                    "AND side = ? AND id != ?", (key, r["symbol"], side, r["id"])).fetchone()[0]
                if others:
                    why = (f"{side} leg has {others} other record(s) for {r['symbol']}; "
                           f"split records are ambiguous")
            if why:
                break
        why = why or _evidence(data, full)
        if why is None:
            leg_pnl = sum(r["pnl"] for r in rows.values())
            if sess["realized_pnl"] is None or abs(leg_pnl - sess["realized_pnl"]) > PNL_TOLERANCE:
                why = f"legs' P&L {leg_pnl:.2f} != session {sess['realized_pnl']}"
        if why:
            notes.append(f"{day}: {why}; left alone")
            continue
        for side, r in rows.items():
            entry, pnl = r["entry_price"], r["pnl"]
            changes.append({
                "session_date": day, "id": r["id"],
                **{k: r[k] for k in GUARDED},
                "old": {k: r[k] for k in CHANGED},
                "new": {"quantity": float(full),
                        "exit_price": blended_exit(side, entry, full, pnl),
                        "return_pct": round(pnl / (entry * full * 100), 6)},
            })
    return changes, notes


def _update(conn: sqlite3.Connection, changes: list[dict], frm: str, to: str) -> None:
    """Set every row from its ``frm`` values to its ``to`` values in one transaction;
    raise (writing nothing) if any row is not exactly in its ``frm`` state."""
    where = " AND ".join(f"{k} IS ?" for k in ("id",) + GUARDED + CHANGED)
    sql = f"UPDATE trades SET quantity = ?, exit_price = ?, return_pct = ? WHERE {where}"
    with conn:                                             # commit, or roll back on raise
        for c in changes:
            a, b = c[frm], c[to]
            cur = conn.execute(sql, (b["quantity"], b["exit_price"], b["return_pct"], c["id"],
                                     *(c[k] for k in GUARDED), *(a[k] for k in CHANGED)))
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
