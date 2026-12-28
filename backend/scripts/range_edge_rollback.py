"""May the app go back to an older version, as far as QQQ range-edge is concerned? (ADR-0032)

    cd backend && python -m scripts.range_edge_rollback /path/to/trading-live.db --target COMMIT

Prints ALLOWED, ALLOWED WITH A WARNING or REFUSED, why, and what to do next. Exit code 0 only
when allowed (with or without a warning). It reads the database file, and the target version's
code from git. It can't write, asks neither the app nor Alpaca, and loads no part of the app, so
it answers when the running version is broken. Whatever it can't read or doesn't recognise is a
refusal.

The target's own code says which of three kinds it is (``MANAGES``, ``COUNTS``):
* it manages range-edge itself: allowed, whatever is held or switched on;
* from part 2b on: its bookkeeping reads range-edge's past days, but it doesn't hold, close or
  book its spreads, even when the strategy is in it and refuses to be switched on;
* before that, or when it can't be read: it would also count a sale of range-edge's delivered
  shares but not their delivery, and take its expired spreads for open ones."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

KEY, MAIN = "qqq_range_edge", "qqq_credit_spread"
# (file, line): one line of code in the target version, each with a test there that it is true.
# Nothing else is a sign: QQQ_KEYS comes with part 2a, before anything counts with it, and the
# strategy's file is there long before it can look after a spread.
COUNTS = "backend/app/broker/ledger.py", "COUNTS_RANGE_EDGE_DAYS = True"                    # part 2b
MANAGES = "backend/app/strategies/qqq_range_edge/strategy.py", "MANAGES_RANGE_EDGE = True"  # phase 5
OFF = {"idle", "stopped"}                                   # StrategyState.status
FINISHING = "exiting"                                       # switched off while it holds a spread
NOTHING_SENT = {"pending", "skipped", "missed", "failed"}
BOOKED = {"closed", "settled"}
HOLDING = {"entering", "open", "closing", "expiry_pending", "error", "shares_open"}
# Marks on a day's data that say an order's end isn't known, or a close isn't finished.
UNFINISHED = ("unsettled", "entry_working", "close_unsettled", "close_blocked")

SWITCH_OFF = "Switch range-edge off on the dashboard, then ask again."
LET_IT_FINISH = ("Stay on this version until those days are booked, then ask again. If this version can't manage "
                 "what is held: close it by hand in Alpaca's own app, then have it booked.")
BOOK_IT = "Have those days' results booked, then ask again."
FORWARD = ("Go back only as far as a version whose bookkeeping knows range-edge (part 2b or later), or stay on this "
           "version and fix forward. For an older version this refusal is permanent.")
CANT_READ = "Stay on this version. Find out why the database can't be read, then ask again."


@dataclass
class Verdict:
    reasons: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked: str = ""
    target: str = ""

    @property
    def allowed(self) -> bool:
        return not self.reasons

    def refuse(self, reason: str, step: str) -> None:
        self.reasons.append(reason)
        if step not in self.steps:
            self.steps.append(step)

    def text(self) -> str:
        lines = ["REFUSED" if not self.allowed else "ALLOWED WITH A WARNING" if self.warnings else "ALLOWED"]
        lines += [f"  - {self.target}"] if self.target else []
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


def decide(status: str | None, days: list[tuple], trades: list[tuple], share: float = 0.0, *,
           counts: bool) -> Verdict:
    """``counts``: the target's bookkeeping reads range-edge's days (part 2b). ``status``: the strategy's own, None when it was never saved. ``days``: (day, status,
    data, realized P&L) of every range-edge day, ``data`` as saved. ``trades``: (symbol, status)
    of every range-edge trade record. ``share``: its saved percentage of the money."""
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
        if data.get("lost") and state not in BOOKED:
            add("lost", day)                     # not a refusal: the mark never goes away
    if status == FINISHING:
        v.refuse("range-edge is switched off, but still finishes its day", LET_IT_FINISH)
    elif status is not None and status not in OFF:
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
    if not counts and ("shares" in found or any("".join(str(s).split()).upper() == "QQQ" for s, _ in trades)):
        when = f": {_days(found['shares'])}" if "shares" in found else ""
        v.refuse(f"range-edge has had QQQ shares delivered{when}. An older version would count their sale but not "
                 "their delivery, so its share count would be wrong for good", FORWARD)
    if "lost" in found:
        v.warnings.append(f"Alpaca never confirmed an entry order of range-edge's on {_days(found['lost'])}. It may "
                          "have filled, and no version of the app shows or books that: look in Alpaca first")
    if "expired" in found and not counts:
        v.warnings += [
            f"range-edge's spreads expired, or were closed at Alpaca, on {len(set(found['expired']))} days "
            f"({_days(found['expired'])}). The "
            "target version takes them for open ones. Nothing is really held, and nothing needs closing",
            "it will report at every start that the account doesn't match, and never that everything is flat. What is "
            "really open is seen and closed in Alpaca's own app"]
    if not counts and any(state in BOOKED for _, state, _, _ in days):
        v.warnings.append("that version sets the real fees it books for range-edge's last few days to 0. It's cents, "
                          "and a later upgrade repairs only the newest days")
    if not counts and share:
        v.warnings.append(f"range-edge has {share:g}% of the money saved. That version doesn't show it: shares saved "
                          "there can add up to more than 100% with it. Set range-edge's share to 0% before going back")
    return v


def read(path: Path) -> tuple[str | None, list[tuple], list[tuple], float]:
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
        share = db.execute("SELECT percent FROM fund_allocations WHERE strategy_key = ?", (KEY,)).fetchone()
        return dict(states).get(KEY), days, trades, float(share[0]) if share else 0.0
    finally:
        db.close()


def _says(commit: str, repo: Path, file: str, line: str) -> bool:
    """Whether the target's ``file`` has this line of code. Raises when git can't show it."""
    code = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{file}"], capture_output=True, text=True,
                          timeout=20, check=True).stdout
    return line in (ln.split("#")[0].rstrip() for ln in code.splitlines())


def target_kind(commit: str | None, repo: Path) -> tuple[str, str]:
    """"manages", "counts" or "older", and that in words."""
    if not commit:
        return "older", "no target version was given, so it is treated as one from before part 2b"
    errors = (OSError, ValueError, subprocess.SubprocessError)
    # A commit's name only, so that nothing here can be read as an option or another path.
    if re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._/-]*", commit):
        try:
            if _says(commit, repo, *MANAGES):
                return "manages", f"the target version ({commit}) manages range-edge itself"
        except errors:
            pass                            # no such file there: a version without the strategy
        try:
            if _says(commit, repo, *COUNTS):
                return "counts", f"the target version ({commit}) still counts range-edge's past days"
            return "older", (f"the target version ({commit}) is from before part 2b: its bookkeeping doesn't know "
                             "range-edge")
        except errors:
            pass
    return "older", f"the target version ({commit}) can't be read, so it is treated as one from before part 2b"


def check(path: Path, commit: str | None = None, repo: Path = Path(__file__).resolve().parents[2]) -> Verdict:
    kind, target = target_kind(commit, repo)
    if kind == "manages":                   # the database doesn't matter then, not even whether it can be read
        return Verdict(target=target, checked="it looks after whatever range-edge holds, and can have it switched on")
    try:
        v = decide(*read(path), counts=kind == "counts")
    except Exception as exc:  # noqa: BLE001 - whatever it is, the answer is no
        v = Verdict()
        v.refuse(f"the database can't be read ({type(exc).__name__}: {exc})", CANT_READ)
    v.target = target
    return v


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="May the app go back to an older version, as far as QQQ range-edge is concerned?")
    ap.add_argument("database", type=Path, help="the database file the app uses, e.g. .../trading-live.db")
    ap.add_argument("--target", metavar="COMMIT", help="the version to go back to; without it, the oldest is assumed")
    a = ap.parse_args(argv)
    verdict = check(a.database, a.target)
    print(f"{a.database.name}: {verdict.text()}")
    return 0 if verdict.allowed else 1


if __name__ == "__main__":
    sys.exit(main())
