"""Keep the Backtests tab current: after each session, add that day to every strategy.

Research only and read-only at the broker: no orders, no trading database, paper keys only.
  * SPY, QQQ and option bars come from Alpaca;
  * XSP 5-minute bars and the XSP iron fly's results come from the XSP job's own files
    (scripts.refresh_xsp_backtest), so this runs after it;
  * SPX 5-minute bars come from the running app's GET /api/market/bars.
The rules are in scripts/comparison_rules.py. Nothing outside this repository is read.

``history.json`` (beside the served snapshot) holds every strategy's days. It starts from a
checked seed, and this job only ever ADDS to it:
  * a day whose market data is missing is left out, tried again for five sessions, and
    never estimated. One missing XSP bar may come from SPX / 10, when the result doesn't
    depend on it, and the tab says so;
  * the last five days it added are worked out again on every run, and the XSP iron fly's
    whole history is compared with its file. If a past day no longer matches, that strategy
    is paused: the pause is saved, shown on the tab, and lifted only by ``--accept KEY``. A
    day that can't be checked again keeps its result, and the tab says that too;
  * the seed's own results are fingerprinted. If they change by any other way than
    ``--accept``, the job refuses to run;
  * each strategy stands alone: one that fails keeps its last good day.
Last, it finishes QQQ range-edge's price record (scripts/range_edge_report.py). That step
can't change this job's result.

    python -m scripts.refresh_comparison_backtest --check          # work it out, write nothing
    python -m scripts.refresh_comparison_backtest                  # catch up now
    python -m scripts.refresh_comparison_backtest --scheduled      # the installed job
    python -m scripts.refresh_comparison_backtest --install-seed FILE
    python -m scripts.refresh_comparison_backtest --set-note KEY "TEXT"
"""
from __future__ import annotations

import argparse
import copy
import csv
import fcntl
import hashlib
import json
import sys
from datetime import date, datetime, time, timedelta
from functools import cache, cached_property
from pathlib import Path
from time import sleep

import httpx

from scripts import refresh_xsp_backtest as xsp_job
from scripts import xsp_full_bt_data as xsp_data
import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from scripts.comparison_rules import ET, RULES, Missing, Result, Session
from scripts.daily_backtest import historical_bars
from app.services import strategy_comparison as sc
from app.services import trading_calendar
from app.services.market import regular_session_close

PUBLISH_DELAY = timedelta(minutes=90)     # QQQ publishes at close + 60, XSP at close + 75
QUIET_FROM = time(8, 30)                  # no work from here until the publish time
XSP_WAIT = timedelta(minutes=30)          # how long to wait for the XSP job's day
RECENT = 5                                # sessions re-checked, and retried when missing
NOTE_LIMIT = 300                          # characters in a --set-note text, to fit the tab
XSP_FLY = "xsp_ironfly"
DATA_URL = "https://data.alpaca.markets"


class RetryLater(Exception):
    """Nothing is known about the day yet: a request failed or time ran out."""


# --- market data ------------------------------------------------------------------------

def _bar(raw: dict) -> dict:
    return {"t": datetime.fromisoformat(raw["t"].replace("Z", "+00:00")).astimezone(ET),
            **{k: raw.get(k) for k in ("o", "h", "l", "c", "vw")}}


class DayData:
    """One session's bars, fetched when a rule asks and shared by the rules that follow."""

    def __init__(self, session: Session, alpaca: httpx.Client, xsp, spx):
        """``xsp`` and ``spx`` give the session's index bars, or raise RetryLater."""
        self.session, self._alpaca, self._xsp, self._spx = session, alpaca, xsp, spx

    def _stock(self, symbol: str, start: datetime, end: datetime, timeframe: str = "1Min") -> list[dict]:
        got = historical_bars(self._alpaca, "/v2/stocks/bars", symbols=symbol, timeframe=timeframe,
                              start=start.isoformat(), end=end.isoformat(), limit=10000,
                              adjustment="raw", feed="sip", sort="asc")
        return [_bar(b) for b in got.get(symbol, [])]

    @cached_property
    def _spy_bars(self) -> list[dict]:
        return self._stock("SPY", self.session.at(9, 30), self.session.close)

    @cached_property
    def _qqq_bars(self) -> list[dict]:
        return self._stock("QQQ", self.session.at(9, 30), self.session.close)

    def spy(self) -> list[dict]:
        return self._spy_bars

    def qqq(self) -> list[dict]:
        return self._qqq_bars

    def spy_close(self) -> float:
        bars = [b for b in self._stock("SPY", self.session.at(0), self.session.at(20), "1Day")
                if b["t"].date() == self.session.day]
        if not bars:
            raise Missing("no SPY closing price")
        return bars[0]["c"]

    def xsp(self) -> list[dict]:
        return self._xsp(self.session)

    def spx(self) -> list[dict]:
        return self._spx(self.session)

    def options(self, symbols: list[str], start: datetime, end: datetime) -> dict[str, list[dict]]:
        got = historical_bars(self._alpaca, "/v1beta1/options/bars", symbols=",".join(symbols),
                              timeframe="1Min", start=start.isoformat(), end=end.isoformat(),
                              limit=10000, sort="asc")
        return {s: [b for b in map(_bar, bars) if start <= b["t"] <= end] for s, bars in got.items()}


class SpxStore:
    """SPX 5-minute bars per day. The app keeps about six trading days, so each is saved."""

    def __init__(self, path: Path):
        self.path = path
        self.days: dict[str, list] = json.loads(path.read_text()) if path.exists() else {}

    def complete(self, s: Session) -> bool:
        return len(self.days.get(s.day.isoformat(), [])) == s.five_minute_bars

    def add(self, bars: list[dict], sessions: list[Session], through: date) -> bool:
        """Save each session's bars. A day with gaps is replaced when the app has more of it;
        an incomplete newest day waits for the next run."""
        added = False
        for s in sessions:
            key = s.day.isoformat()
            if self.complete(s):
                continue
            got, _ = xsp_job.session_bars(bars, {"date": key, "open": "09:30",
                                                 "close": f"{s.close:%H:%M}"})
            if got and len(got) > len(self.days.get(key, [])) and (
                    len(got) == s.five_minute_bars or s.day < through):
                self.days[key] = [[f"{b['t']:%H:%M}", b["open"], b["high"], b["low"], b["close"]] for b in got]
                added = True
        return added

    def bars(self, session: Session) -> list[dict]:
        return [{"t": session.at(int(t[:2]), int(t[3:])), "o": o, "h": h, "l": lo, "c": c}
                for t, o, h, lo, c in self.days.get(session.day.isoformat(), [])]

    def save(self) -> None:
        xsp_job._atomic(self.path, json.dumps(self.days, separators=(",", ":")))


# --- one strategy's history -------------------------------------------------------------
# {"about": {...}, "seed_through": day, "days": {day: pnl},
#  "no_trade": {day: why}, "missing": {day: why}, "filled": {day: how},
#  "unverified": {day: why}, "paused": {day: {"was": result, "now": result}}}
# "filled" names a price found another way (Result.note). "unverified" days have a result that
# couldn't be worked out again. "paused" holds what changed; both wait for --accept, but an
# unverified day also clears when a later check matches. "settled" days were accepted by a
# person without a new result to compare, so they aren't checked again.

def checked_through(h: dict) -> str:
    return max([*h["days"], *h["no_trade"]])


def _outcome(h: dict, day: str):
    return h["days"][day] if day in h["days"] else "no trade" if day in h["no_trade"] else None


def _put(h: dict, day: str, pnl: float | None, reason: str = "", note: str = "") -> None:
    for part in ("days", "no_trade", "missing"):
        h[part].pop(day, None)
    h.setdefault("filled", {}).pop(day, None)
    if note:
        h["filled"][day] = note
    if pnl is None:
        h["no_trade"][day] = reason
    else:
        h["days"][day] = pnl


def _same(a, b) -> bool:
    if isinstance(a, float | int) and isinstance(b, float | int):
        return abs(a - b) < 0.005
    return a == b


def _label(day: str) -> str:
    return f"{date.fromisoformat(day):%b} {int(day[8:])}"


class Changed(Exception):
    """A past day no longer matches: keep the history as it is and ask a person."""

    def __init__(self, days: dict[str, dict]):
        super().__init__("a past day changed")
        self.days = days


def _changes(h: dict, days: dict[str, object], accept: bool, key: str) -> None:
    changed = {d: {"was": _outcome(h, d), "now": v} for d, v in sorted(days.items())
               if not _same(_outcome(h, d), v)}
    for d, c in changed.items():
        print(f"{key}: {d} was {c['was']}, now {c['now']}" + (" (accepted)" if accept else ""), flush=True)
    if changed and not accept:
        raise Changed(changed)
    for d, c in changed.items():
        if c["now"] is None:                # the source no longer has this day at all
            h["days"].pop(d, None), h["no_trade"].pop(d, None)
            h["missing"][d] = "its result was withdrawn"
        else:
            _put(h, d, None if c["now"] == "no trade" else c["now"], "re-checked")


def _attempt(key: str, session: Session, data_for) -> Result:
    """One rule on one day. A fault that a retry could fix is RetryLater; anything else
    unexpected is the day's own problem, so it can't hold up the days after it."""
    try:
        return RULES[key](session, data_for(session))
    except (Missing, RetryLater):
        raise
    except Exception as exc:  # noqa: BLE001
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        # The type only: a request's text can hold the address and the reply.
        print(f"WARNING: {key} {session.day}: {type(exc).__name__}" + (f" {status}" if status else ""),
              file=sys.stderr, flush=True)
        if isinstance(exc, httpx.TransportError) or status == 429 or (status or 0) >= 500:
            raise RetryLater from None
        raise Missing("its prices couldn't be read") from None


def extend(key: str, h: dict, sessions: list[Session], data_for, *, accept: bool = False) -> bool:
    """Check this job's newest days again, then add the new ones, in order. False when it
    had to stop early; what it had finished by then is kept."""
    unverified = h.setdefault("unverified", {})
    paused = h.get("paused") or {}
    if paused and not accept:
        return True
    added = [s for s in sessions if _outcome(h, s.day.isoformat()) is not None]
    due = [s for s in added if s.day.isoformat() not in h.get("settled", [])
           and (s in added[-RECENT:] or s.day.isoformat() in {*unverified, *paused})]
    again = {}
    try:
        for s in due:
            day = s.day.isoformat()
            try:
                result = _attempt(key, s, data_for)
            except Missing as why:
                # Not a different result, but not a confirmed one either: revised prices can
                # point the rule at an option that never traded. Say so until it's settled.
                if accept:
                    unverified.pop(day, None)
                    h["settled"] = sorted({*h.get("settled", []), day})
                    if day in paused:       # the changed result a person has now looked at
                        again[day] = paused[day]["now"]
                else:
                    unverified[day] = str(why)
            else:
                unverified.pop(day, None)
                again[day] = "no trade" if result.pnl is None else result.pnl
        _changes(h, again, accept, key)
        h.pop("paused", None)
        recent = {s.day for s in sessions[-RECENT:]}
        for s in sessions:
            day = s.day.isoformat()
            if _outcome(h, day) is not None or (day in h["missing"] and s.day not in recent):
                continue
            try:
                result = _attempt(key, s, data_for)
            except Missing as why:
                h["missing"][day] = str(why)
            else:
                _put(h, day, result.pnl, result.reason, result.note)
    except RetryLater:
        return False
    return True


def copy_xsp_fly(h: dict, rows: list[dict], through: date, *, accept: bool = False) -> str | None:
    """The XSP iron fly as its own job published it, up to ``through``. Returns the day it is
    waiting for, when that day still has a provisional settlement."""
    if h.get("paused") and not accept:
        return None
    start, last, waiting = min(h["days"]), checked_through(h), None
    source: dict[str, tuple[str, object, str]] = {}
    for r in rows:
        if start <= r["date"] <= through.isoformat():
            if r["date"] > last and not r["settle_src"].startswith("official"):
                waiting = r["date"]         # provisional: its P&L can still change
                break
            if r["status"] == "traded":
                source[r["date"]] = ("days", round(float(r["pnl"]), 2), "")
            elif r["kind"] == "rule":
                source[r["date"]] = ("no_trade", "no trade", r["reason"])
            else:
                source[r["date"]] = ("missing", None, r["reason"])
    # Every past result, and any result that appears on an old gap: both rewrite the past.
    past = {d: source.get(d, (None, None))[1] for d in [*h["days"], *h["no_trade"]]}
    past |= {d: v[1] for d, v in source.items() if d <= last and v[1] is not None}
    _changes(h, past, accept, XSP_FLY)
    h.pop("paused", None)
    for d, (part, value, reason) in source.items():
        if part == "missing" and _outcome(h, d) is None:
            h["missing"][d] = reason
        elif part != "missing" and d > last:
            _put(h, d, None if part == "no_trade" else value, reason)
    return waiting


def note_for(h: dict, sessions: list[Session], *, finished: bool = True, waiting: str | None = None) -> str | None:
    """The one sentence shown beside a strategy, or None when there is nothing to say. What
    needs a person comes first."""
    recent = [s.day.isoformat() for s in sessions[-RECENT:]]
    gaps = [d for d in recent if d in h["missing"]]
    filled = [d for d in recent if d in h.get("filled", {})]
    note = None
    if h.get("paused"):
        note = f"Updates are paused: the result for {_label(min(h['paused']))} changed and needs a check."
    elif not finished:
        note = "The latest update didn't finish; it will be tried again."
    elif h.get("unverified"):
        note = f"The result for {_label(max(h['unverified']))} couldn't be checked again."
    elif waiting:
        note = f"Waiting for the official settlement of {_label(waiting)}."
    elif gaps:
        note = f"{_label(gaps[-1])} is left out: {h['missing'][gaps[-1]]}."
    elif filled:
        note = f"{_label(filled[-1])}: {h['filled'][filled[-1]]}."
    return note and note[:sc.NOTE_LENGTH]


# --- the job ----------------------------------------------------------------------------

def _paths() -> tuple[Path, Path, Path]:
    folder = sc.snapshot_path(xsp_data.DATA_ROOT).parent
    return folder / "history.json", folder / "spx_5m.json", folder / ".refresh.lock"


def seed_sha1(strategies: dict) -> str:
    """A fingerprint of the results each strategy started with. New days don't change it."""
    frozen = {k: [sorted([d, p] for d, p in h["days"].items() if d <= h["seed_through"]),
                  sorted(d for d in h["no_trade"] if d <= h["seed_through"]), h["seed_through"]]
              for k, h in strategies.items()}
    return hashlib.sha1(json.dumps(frozen, sort_keys=True).encode()).hexdigest()


def load_history(path: Path) -> dict:
    history = json.loads(path.read_text())
    if history.get("schema") != 1 or set(history["strategies"]) != set(sc.STRATEGIES):
        raise ValueError("history.json doesn't list exactly the comparison's strategies")
    return history


def snapshot_from(history: dict, notes: dict[str, str | None], expected: date, now=None) -> dict:
    rows, about = [], []
    for key, h in history["strategies"].items():
        through = checked_through(h)
        rows += [{"strategy": key, "date": d, "pnl": p} for d, p in sorted(h["days"].items())]
        about.append({**h["about"], "strategy": key, "underlying": sc.STRATEGIES[key],
                      "checked_through": through, "status_note": notes.get(key),
                      "missing_days": sorted(d for d in h["missing"] if d < through)})
    return sc.build_snapshot({"rows": rows, "expected_through": expected.isoformat()},
                             {"rows": about}, now=now)


def sessions_between(after: str, through: date) -> list[Session]:
    out, day = [], date.fromisoformat(after) + timedelta(days=1)
    while day <= through:
        close = regular_session_close(day)
        if close is not None:
            out.append(Session(close.astimezone(ET)))
        day += timedelta(days=1)
    return out


def last_session(through: date) -> date:
    for back in range(trading_calendar.NEXT_SCAN_DAYS):
        if regular_session_close(through - timedelta(days=back)) is not None:
            return through - timedelta(days=back)
    raise RuntimeError("the trading calendar isn't available")


def _read_xsp_fly() -> list[dict]:
    with (xsp_data.OUT / "xsp_full_backtest_days.csv").open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def refresh(through: date, *, alpaca=None, app=None, check: bool = False, accept: str | None = None,
            now: datetime | None = None, stop_at: datetime | None = None, now_fn=None) -> bool:
    """Bring every strategy up to ``through`` and publish. False when something failed that
    a retry could fix (a request that didn't work), not when market data is simply missing.
    ``stop_at`` is the start of the quiet window: nothing more is requested from then on."""
    now_fn = now_fn or (lambda: datetime.now(ET))
    history_path, spx_path, lock_path = _paths()
    if not history_path.exists():
        print("No history yet (see --install-seed): nothing to do.", flush=True)
        return True
    through = last_session(through)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A comparison refresh is already running: nothing was done.", file=sys.stderr, flush=True)
            return False
        history = load_history(history_path)
        if history.get("seed_sha1") != seed_sha1(history["strategies"]):
            print("REFUSED: the results this job started from have changed. Nothing was written. Compare "
                  "history.json with the seed that was installed.", file=sys.stderr, flush=True)
            return False
        before = copy.deepcopy(history)
        strategies = history["strategies"]
        sessions = {k: sessions_between(h["seed_through"], through) for k, h in strategies.items()}
        ok = True

        def in_time() -> bool:
            return stop_at is None or now_fn() < stop_at

        store, app_failed = SpxStore(spx_path), False
        newest = max(sessions.values(), key=len)[-RECENT:]      # the app keeps about six days
        if not all(store.complete(s) for s in newest) and in_time():
            own = app is None
            try:
                app = app or httpx.Client(base_url=xsp_job.APP_URL, timeout=30, headers=xsp_job.app_headers())
                if store.add(xsp_job.app_bars(app, "SPX", "5m"), newest, through) and not check:
                    store.save()
            except (httpx.HTTPError, ValueError) as exc:
                print(f"WARNING: no SPX bars from the app ({type(exc).__name__})", file=sys.stderr, flush=True)
                app_failed = True
            finally:
                if own and app is not None:
                    app.close()

        @cache
        def xsp_days() -> dict[str, list[dict]] | None:
            try:
                return xsp_data.load_spot()
            except (OSError, ValueError, KeyError) as exc:
                print(f"WARNING: the XSP bars can't be read ({type(exc).__name__})", file=sys.stderr, flush=True)
                return None

        def xsp(s: Session) -> list[dict]:
            if (days := xsp_days()) is None:
                raise RetryLater
            return days.get(s.day.isoformat(), [])

        def spx(s: Session) -> list[dict]:
            if app_failed and s.day.isoformat() not in store.days:
                raise RetryLater
            return store.bars(s)

        @cache
        def bars_for(s: Session) -> DayData:
            return DayData(s, alpaca, xsp, spx)

        def data_for(s: Session) -> DayData:
            if not in_time():
                raise RetryLater
            return bars_for(s)

        notes: dict[str, str | None] = {}
        for key in strategies:
            work, finished, waiting = copy.deepcopy(strategies[key]), True, None
            try:
                if key == XSP_FLY:
                    waiting = copy_xsp_fly(work, _read_xsp_fly(), through, accept=accept == key)
                else:
                    finished = extend(key, work, sessions[key], data_for, accept=accept == key)
                strategies[key] = work
            except Changed as exc:
                strategies[key]["paused"] = exc.days
            except Exception as exc:  # noqa: BLE001 - one strategy never blocks the others
                finished = False
                print(f"WARNING: {key} not updated ({type(exc).__name__})", file=sys.stderr, flush=True)
            ok = ok and finished
            h = strategies[key]
            if h.get("paused"):
                print(f"WARNING: {key} is paused at {checked_through(h)}: {', '.join(h['paused'])} changed. "
                      f"Look into it, then run with --accept {key}.", file=sys.stderr, flush=True)
            notes[key] = note_for(h, sessions[key], finished=finished, waiting=waiting)
            print(f"{key}: through {checked_through(h)}" + (f". {notes[key]}" if notes[key] else ""), flush=True)

        snapshot = snapshot_from(history, notes, through, now)
        if check:
            print("Check only: nothing written.", flush=True)
            return ok
        if accept:                            # the one way a starting result may change
            history["seed_sha1"] = seed_sha1(strategies)
        if history != before:
            xsp_job._atomic(history_path, json.dumps(history, separators=(",", ":"), ensure_ascii=False))
        served = sc.snapshot_path(xsp_data.DATA_ROOT)
        try:
            old = json.loads(served.read_text())
        except (OSError, ValueError):
            old = {}
        if {**old, "published_at": None} == {**snapshot, "published_at": None}:
            print(f"Already published through {through}.", flush=True)
        else:
            sc.write_snapshot(snapshot, xsp_data.DATA_ROOT)
            print(f"Published the comparison through {through}.", flush=True)
        return ok


def install_seed(source: Path) -> int:
    """Put a checked history in place, once. It must build a valid snapshot first."""
    history_path, _, _ = _paths()
    if history_path.exists():
        print("There is already a history; nothing changed.", file=sys.stderr)
        return 1
    seed = load_history(source)
    seed["seed_sha1"] = seed_sha1(seed["strategies"])
    snapshot = snapshot_from(seed, {}, date.fromisoformat(max(checked_through(h) for h in seed["strategies"].values())))
    history_path.parent.mkdir(parents=True, exist_ok=True)
    xsp_job._atomic(history_path, json.dumps(seed, separators=(",", ":"), ensure_ascii=False))
    print(f"History installed: {len(snapshot['strategies'])} strategies, "
          f"{sum(map(len, snapshot['daily'].values())):,} days, through {snapshot['data_through']}, fingerprint {seed['seed_sha1']}")
    return 0


def finish_range_edge(alpaca, through: date) -> None:
    """Add the backtest's prices to QQQ range-edge's record (ADR-0032). Whatever goes wrong,
    even in loading that file, is logged and forgotten: the comparison is already published,
    and the next run fills in what is missing."""
    try:
        from scripts import range_edge_report
        print(range_edge_report.update(alpaca, xsp_data.DATA_ROOT / "range_edge", last_session(through)), flush=True)
    except Exception as exc:  # noqa: BLE001
        # The type only: a request's text can hold the address and the reply.
        print(f"WARNING: range-edge's record wasn't updated ({type(exc).__name__})", file=sys.stderr, flush=True)


def set_note(key: str, text: str) -> int:
    """Change the note under one strategy's name. It shows at the next publish; no result
    changes. The text is checked like the rest of the snapshot (no file paths). Whether it
    is fit to be read by everyone who can open the tab is for the person who writes it."""
    history_path, _, lock_path = _paths()
    text = text.strip()
    if len(text) > NOTE_LIMIT or not text.isprintable():
        print(f"Nothing changed: a note is one line of plain text, up to {NOTE_LIMIT} characters.", file=sys.stderr)
        return 1
    if key not in sc.STRATEGIES or not history_path.exists():
        print("No such strategy, or no history yet; nothing changed.", file=sys.stderr)
        return 1
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A comparison refresh is running; nothing changed. Try again.", file=sys.stderr)
            return 1
        history = load_history(history_path)
        about = history["strategies"][key]["about"]
        old, about["note"] = about["note"], text
        try:
            snapshot_from(history, {}, date.fromisoformat(max(map(checked_through, history["strategies"].values()))))
        except sc.InvalidData as exc:
            print(f"Nothing changed: {exc}", file=sys.stderr)
            return 1
        xsp_job._atomic(history_path, json.dumps(history, separators=(",", ":"), ensure_ascii=False))
    print(f"{key} note was: {old!r}\nIt is now: {about['note']!r}. It shows at the next publish.")
    return 0


def _xsp_published() -> str:
    marker = xsp_data.OUT / "published.json"
    return json.loads(marker.read_text()).get("through") or "" if marker.exists() else ""


def run_on_schedule(work, *, scheduled: bool, now_fn=None, sleep_fn=sleep) -> bool:
    """``work(day, stop_at)`` at close + 90 minutes, and a catch-up through the previous
    session when started before 08:30, which stops there. Nothing runs between those on a
    trading day. Without a calendar the quiet window is unknown, so nothing runs at all."""
    now_fn = now_fn or (lambda: datetime.now(ET))
    while True:
        now = now_fn()
        if not trading_calendar.covered(now.date()):
            print("The trading calendar isn't available: nothing was done.", file=sys.stderr, flush=True)
            return False
        close = regular_session_close(now.date())
        due = close + PUBLISH_DELAY if close else None
        if due is not None and now < due:
            early = now.time() < QUIET_FROM
            quiet = datetime.combine(now.date(), QUIET_FROM, ET)
            done = work(now.date() - timedelta(days=1), quiet) if early else True
            if not scheduled:
                if not early:
                    print(f"Deferred: no work between 08:30 and {due:%H:%M} ET on a trading day.", flush=True)
                return done
            print(f"Waiting to publish {now.date()} at {due:%H:%M} ET.", flush=True)
            while (left := (due - now_fn()).total_seconds()) > 0:
                sleep_fn(min(left, 60))
            continue                          # read the clock again: the Mac may have slept
        day = last_session(now.date())
        give_up = now_fn() + XSP_WAIT
        while scheduled and _xsp_published() < day.isoformat() and now_fn() < give_up:
            sleep_fn(60)
        return work(day, None)


def main(argv: list[str] | None = None) -> int:
    from app.broker import account_mode, alpaca_client
    ap = argparse.ArgumentParser(description="Add each session to the strategy comparison.")
    ap.add_argument("--scheduled", action="store_true", help="wait for close + 90 minutes, then publish")
    ap.add_argument("--check", action="store_true", help="work it out and report; write nothing")
    ap.add_argument("--accept", choices=sorted(sc.STRATEGIES), help="take a paused strategy's changed days")
    ap.add_argument("--install-seed", type=Path, metavar="FILE", help="put the first history in place")
    ap.add_argument("--set-note", nargs=2, metavar=("KEY", "TEXT"), help="change a strategy's note; an empty text removes it. Everyone who can open the tab "
                         "reads it: no account figures")
    a = ap.parse_args(argv)
    if (a.set_note or a.install_seed) and (a.check or a.scheduled or a.accept or (a.set_note and a.install_seed)):
        ap.error("--set-note and --install-seed write at once and can't be combined with another option")
    if a.install_seed:
        return install_seed(a.install_seed)
    if a.set_note:
        return set_note(*a.set_note)
    if account_mode.mode() != account_mode.PAPER:
        print("Refusing to run: this job uses the paper keys only.", file=sys.stderr)
        return 1
    with httpx.Client(base_url=DATA_URL, headers=alpaca_client.headers(), timeout=45) as alpaca:
        def work(day: date, stop_at: datetime | None) -> bool:
            done = refresh(day, alpaca=alpaca, check=a.check, accept=a.accept, stop_at=stop_at)
            if not (a.check or a.accept) and (stop_at is None or datetime.now(ET) < stop_at):
                finish_range_edge(alpaca, day)
            return done
        ok = run_on_schedule(work, scheduled=a.scheduled)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
