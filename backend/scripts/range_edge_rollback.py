"""May the app go back to a version that doesn't know QQQ range-edge? (ADR-0032, rollback)

    cd backend && python -m scripts.range_edge_rollback /path/to/trading-live.db

Prints ALLOWED or REFUSED, why, and what to do next. Exit code 0 only when allowed. It reads
the database file and nothing else: it can't write, asks neither the app nor Alpaca, and loads
no part of the app, so it answers when the running version is broken. Whatever it can't read or
doesn't recognise is a refusal.

An older version doesn't manage range-edge: it wouldn't hold, close or book its spreads, and it
would count a sale of its delivered shares but not their delivery."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

KEY, MAIN = "qqq_range_edge", "qqq_credit_spread"
OFF = {"idle", "stopped"}                                   # StrategyState.status
NOTHING_SENT = {"pending", "skipped", "missed", "failed"}
BOOKED = {"closed", "settled"}
HOLDING = {"entering", "open", "closing", "expiry_pending", "error", "shares_open"}
# Marks on a day's data that say an order's end isn't known, or a close isn't finished.
UNFINISHED = ("unsettled", "entry_working", "close_unsettled", "close_blocked")

SWITCH_OFF = "Switch range-edge off on the dashboard, then ask again."
LET_IT_FINISH = ("Stay on this version until those days are booked, then ask again. If this version can't manage "
                 "what is held: close it by hand in Alpaca's own app, then have it booked.")
BOOK_IT = "Have those days' results booked, then ask again."
FORWARD = "Stay on this version and fix forward. This refusal is permanent."
CANT_READ = "Stay on this version. Find out why the database can't be read, then ask again."


@dataclass
class Verdict:
    reasons: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked: str = ""

    @property
    def allowed(self) -> bool:
        return not self.reasons

    def refuse(self, reason: str, step: str) -> None:
        self.reasons.append(reason)
        if step not in self.steps:
            self.steps.append(step)

    def text(self) -> str:
        lines = ["ALLOWED" if self.allowed else "REFUSED"]
        lines += [f"  - {r}" for r in self.reasons] or [f"  - {self.checked}"]
        if self.warnings:
            lines += ["Know this first:"] + [f"  - {w}" for w in self.warnings]
        if self.steps:
            lines += ["What to do next:"] + [f"  {n}. {s}" for n, s in enumerate(self.steps, 1)]
        return "\n".join(lines)


def _days(days: list[str]) -> str:
    """"2027-01-20", or the first three and how many more."""
    days = sorted(set(days))
    return ", ".join(days[:3]) + (f" and {len(days) - 3} more" if len(days) > 3 else "")


def decide(status: str | None, days: list[tuple], trades: list[tuple]) -> Verdict:
    """``status``: the strategy's own, None when it was never saved. ``days``: (day, status,
    data, realized P&L) of every range-edge day, ``data`` as saved. ``trades``: (symbol, status)
    of every range-edge trade record."""
    v = Verdict(checked=f"range-edge is off, holds nothing and has nothing left to book ({len(days)} days on record)")
    found: dict[str, list[str]] = {}

    def add(kind: str, day) -> None:
        found.setdefault(kind, []).append(str(day))
    for day, state, raw, pnl in days:
        try:
            data = json.loads(raw) if isinstance(raw, str) else {} if raw is None else raw
            proof = data.get("expiry") or {}
            shares = int(proof.get("shares") or 0) or proof.get("stock_trade_id") or proof.get("stock_fills")
            legs = proof.get("legs")
        except (AttributeError, TypeError, ValueError):
            add("unreadable", day)
            continue
        if shares or state == "shares_open":
            add("shares", day)
        if state in HOLDING or any(data.get(k) for k in UNFINISHED):
            add("held", day)
        elif state in BOOKED and pnl is None:
            add("unbooked", day)
        elif state not in BOOKED | NOTHING_SENT:
            add("unknown", day)
        if legs:
            add("expired", day)
    if status is not None and status not in OFF:
        v.refuse(f"range-edge is switched on ({status}). The saved \"on\" would start it again at the next upgrade",
                 SWITCH_OFF)
    if "held" in found:
        v.refuse(f"range-edge still holds something, or an order's end isn't known: {_days(found['held'])}",
                 LET_IT_FINISH)
    if n := sum(s != "closed" for _, s in trades):
        v.refuse(f"range-edge has {n} open trade record{'s' if n > 1 else ''}", LET_IT_FINISH)
    if "unbooked" in found:
        v.refuse(f"range-edge has days without a booked result: {_days(found['unbooked'])}", BOOK_IT)
    if "unknown" in found:
        v.refuse(f"range-edge has days in a state this check doesn't know: {_days(found['unknown'])}", LET_IT_FINISH)
    if "unreadable" in found:
        v.refuse(f"range-edge's days can't be read: {_days(found['unreadable'])}", CANT_READ)
    if "shares" in found or any("".join(str(s).split()).upper() == "QQQ" for s, _ in trades):
        when = f": {_days(found['shares'])}" if "shares" in found else ""
        v.refuse(f"range-edge has had QQQ shares delivered{when}. An older version would count their sale but not "
                 "their delivery, so its share count would be wrong for good", FORWARD)
    if "expired" in found:
        v.warnings.append(f"range-edge held spreads to expiry on {len(set(found['expired']))} days. An older version "
                          "doesn't know they expired: it will report at every start that the account doesn't match. "
                          f"Nothing is held, and nothing needs closing ({_days(found['expired'])})")
    return v


def read(path: Path) -> tuple[str | None, list[tuple], list[tuple]]:
    """Range-edge's rows, read in one moment. Opened read-only: a missing file is an error."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10, isolation_level=None)
    try:
        db.execute("BEGIN")
        states = db.execute("SELECT key, status FROM strategy_state").fetchall()
        # The right kind of file, not an empty or a different one.
        if MAIN not in dict(states):
            raise ValueError("it isn't a trading database: the main QQQ strategy isn't in it")
        days = db.execute("SELECT session_date, status, data, realized_pnl FROM qqq_spread_sessions "
                          "WHERE strategy_key = ? ORDER BY session_date", (KEY,)).fetchall()
        trades = db.execute("SELECT symbol, status FROM trades WHERE strategy_key = ?", (KEY,)).fetchall()
        return dict(states).get(KEY), days, trades
    finally:
        db.close()


def check(path: Path) -> Verdict:
    try:
        return decide(*read(path))
    except Exception as exc:  # noqa: BLE001 - whatever it is, the answer is no
        v = Verdict()
        v.refuse(f"the database can't be read ({type(exc).__name__}: {exc})", CANT_READ)
        return v


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="May the app go back to a version without QQQ range-edge?")
    ap.add_argument("database", type=Path, help="the database file the app uses, e.g. .../trading-live.db")
    path = ap.parse_args(argv).database
    verdict = check(path)
    print(f"{path.name}: {verdict.text()}")
    return 0 if verdict.allowed else 1


if __name__ == "__main__":
    sys.exit(main())
