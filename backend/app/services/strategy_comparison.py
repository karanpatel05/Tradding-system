"""The strategy comparison on the Backtests tab: research backtests side by side.

Research only. It never reads live or paper trades, and nothing here can reach a broker or
a trading database. ``scripts/publish_strategy_comparison.py`` writes one snapshot into the
history cache; this module validates it, computes every statistic from its daily rows and
serves the result. P&L is dollars per 1 unit (1 contract, spread, fly or condor).

Definitions (the user's): a win is pnl > 0; a $0 day ends both streaks; drawdown is the
cumulative P&L minus its running peak, and the peak starts at 0; Sharpe uses traded days
only, the sample standard deviation and sqrt(252). Values are never rounded here.

Freshness is optional, so a file without it still reads (and an older app ignores it):
``checked_through`` is the last day a strategy was evaluated for, which can be later than
its last trade; ``missing_days`` are earlier days left out for want of market data;
``status_note`` is one sentence about something new; ``expected_through`` is the last
trading day the publish covered. None means unknown, never current."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("trading.strategy_comparison")

SCHEMA = 1
UNDERLYINGS = ("SPY", "QQQ", "XSP", "SPX")
# Every strategy the comparison knows, with its underlying. A new one is added here first,
# so a renamed or half-built source can't publish something else.
STRATEGIES = {
    "spy_straddle": "SPY", "xsp_ironfly": "XSP",
    "qqq_1w": "QQQ", "qqq_2w": "QQQ", "qqq_re_1w": "QQQ", "qqq_re_2w": "QQQ",
    "xsp_1w": "XSP", "xsp_2w": "XSP",
    "spx_5w": "SPX", "spx_10w": "SPX", "spx_put_10am": "SPX",
}
# Taken off the tab (the user, 2026-12-26: the SPY iron fly). The research files still list
# it and an earlier snapshot still holds it, so its rows are dropped, never refused.
RETIRED = frozenset({"spy_ironfly"})
# Results that flatter a strategy: shown beside its name wherever it is ranked. None now.
FLAGS: dict[str, str] = {}
TEXT_FIELDS = ("name", "config", "fills", "note")      # all that is ever served
NOTE_LENGTH = 160
# A session is expected in the file this long after its close: the nightly job publishes at
# close + 90 minutes, and retries.
PUBLISH_GRACE = timedelta(hours=3)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_LOCAL_PATH = re.compile(r"/Users/|/home/|/private/|~/|[A-Za-z]:\\|\.(?:csv|py|json)\b")


class InvalidData(ValueError):
    """The source files or a snapshot can't be published or shown; the text says why."""


# --- validation -----------------------------------------------------------------------

def _day(value, today: date) -> str:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise InvalidData(f"not a YYYY-MM-DD date: {value!r}")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise InvalidData(f"not a real date: {value!r}") from None
    if day.weekday() > 4:
        raise InvalidData(f"{value} is a weekend")
    if day > today:
        raise InvalidData(f"{value} is in the future")
    return value


def _session(value, today: date, what: str, calendar: bool) -> str:
    from app.services.market import regular_session_close
    try:
        day = _day(value, today)
    except InvalidData as exc:
        raise InvalidData(f"{what}: {exc}") from None
    if calendar and regular_session_close(date.fromisoformat(day)) is None:
        raise InvalidData(f"{what}: {day} is not a trading day")
    return day


def _freshness(row: dict, key: str, traded: dict, today: date, calendar: bool) -> dict:
    """A strategy's optional freshness fields, checked against its own days."""
    through, missing, note = (row.get(f) for f in ("checked_through", "missing_days", "status_note"))
    if through is not None:
        through = _session(through, today, f"{key} checked_through", calendar)
        if through < max(traded):
            raise InvalidData(f"{key} checked_through is before its last trade")
    if missing is not None:
        if not isinstance(missing, list) or through is None:
            raise InvalidData(f"{key} missing_days needs a list and a checked_through")
        missing = [_session(d, today, f"{key} missing_days", calendar) for d in missing]
        if missing != sorted(set(missing)) or (missing and missing[-1] >= through):
            raise InvalidData(f"{key} missing_days must be sorted, unique and before checked_through")
        if both := traded.keys() & set(missing):
            raise InvalidData(f"{key} has a result and a gap on {min(both)}")
    if note is not None and (not isinstance(note, str) or not note.strip()
                             or len(note) > NOTE_LENGTH or _LOCAL_PATH.search(note)):
        raise InvalidData(f"{key} status_note is not usable")
    return {"checked_through": through, "missing_days": missing, "status_note": note}


def _rows(payload, label: str) -> list:
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise InvalidData(f"{label}: no rows")
    if not all(isinstance(r, dict) for r in rows):
        raise InvalidData(f"{label}: a row is not an object")
    return [r for r in rows if r.get("strategy") not in RETIRED]


def build_snapshot(daily_payload, strategies_payload, now: datetime | None = None, *,
                   calendar: bool = True) -> dict:
    """One validated snapshot from the two source files, or InvalidData. Only the listed
    fields are copied: the sources' ``meta`` and ``source_file`` hold local paths.
    ``calendar`` checks the freshness dates against the trading calendar: when publishing,
    not when reading, because the app can learn later that a day was closed."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    strategies, fresh = [], {}
    for r in _rows(strategies_payload, "strategies.json"):
        key = r.get("strategy")
        if key not in STRATEGIES:
            raise InvalidData(f"strategies.json: unknown strategy {key!r}")
        if any(s["strategy"] == key for s in strategies):
            raise InvalidData(f"strategies.json: {key} is listed twice")
        if r.get("underlying") != STRATEGIES[key]:
            raise InvalidData(f"strategies.json: {key} should be on {STRATEGIES[key]}")
        for field in TEXT_FIELDS:
            text = r.get(field)
            if not isinstance(text, str) or (not text.strip() and field != "note"):
                raise InvalidData(f"strategies.json: {key} has no {field}")
            if _LOCAL_PATH.search(text):
                raise InvalidData(f"strategies.json: {key} {field} holds a file path")
        strategies.append({"strategy": key, "underlying": STRATEGIES[key],
                           **{f: r[f] for f in TEXT_FIELDS}})
        fresh[key] = r
    if missing := sorted(set(STRATEGIES) - {s["strategy"] for s in strategies}):
        raise InvalidData(f"strategies.json: missing {', '.join(missing)}")

    daily: dict[str, dict[str, float]] = {key: {} for key in STRATEGIES}
    for n, r in enumerate(_rows(daily_payload, "daily_pnl.json"), 1):
        key, pnl = r.get("strategy"), r.get("pnl")
        if key not in daily:
            raise InvalidData(f"daily_pnl.json row {n}: unknown strategy {key!r}")
        try:
            day = _day(r.get("date"), today)
        except InvalidData as exc:
            raise InvalidData(f"daily_pnl.json row {n}: {exc}") from None
        if isinstance(pnl, bool) or not isinstance(pnl, (int, float)) or not math.isfinite(pnl):
            raise InvalidData(f"daily_pnl.json row {n}: P&L is not a finite number")
        if day in daily[key]:
            raise InvalidData(f"daily_pnl.json row {n}: {key} has {day} twice")
        daily[key][day] = pnl
    if empty := sorted(k for k, days in daily.items() if not days):
        raise InvalidData(f"daily_pnl.json: no days for {', '.join(empty)}")
    for s in strategies:
        s.update(_freshness(fresh[s["strategy"]], s["strategy"], daily[s["strategy"]], today, calendar))
    expected = daily_payload.get("expected_through")
    if expected is not None:
        expected = _session(expected, today, "expected_through", calendar)
    return {
        "schema": SCHEMA,
        "published_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "data_through": max(max(days) for days in daily.values()),
        "expected_through": expected,
        "strategies": strategies,
        "daily": {k: sorted([d, p] for d, p in days.items()) for k, days in daily.items()},
    }


# --- the snapshot file ----------------------------------------------------------------

def snapshot_path(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / "strategy_comparison" / "snapshot.json"


def write_snapshot(snapshot: dict, cache_dir: str | Path) -> Path:
    """Replace the snapshot in one step: a reader sees the old file or the new one."""
    path = snapshot_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".snapshot-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(snapshot, out, allow_nan=False, separators=(",", ":"), ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)             # mkstemp's 0600 would hide it from the container user
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


# --- statistics -----------------------------------------------------------------------

def _longest(flags) -> int:
    best = run = 0
    for flag in flags:
        run = run + 1 if flag else 0
        best = max(best, run)
    return best


def equity(pnls: list[float]) -> list[float]:
    out, total = [], 0.0
    for p in pnls:
        total += p
        out.append(total)
    return out


def max_drawdown(curve: list[float]) -> float:
    peak = worst = 0.0
    for value in curve:
        peak = max(peak, value)
        worst = min(worst, value - peak)
    return worst


def stats(pnls: list[float]) -> dict:
    """The scorecard for one strategy's traded days, in date order. A figure that can't be
    worked out (no drawdown, fewer than two days, no variation) is None."""
    n = len(pnls)
    total = math.fsum(pnls)
    mean = total / n
    drawdown = max_drawdown(equity(pnls))
    sd = math.sqrt(math.fsum((p - mean) ** 2 for p in pnls) / (n - 1)) if n > 1 else 0.0
    return {
        "days": n,
        "total": total,
        "win_pct": 100 * sum(p > 0 for p in pnls) / n,
        "win_streak": _longest(p > 0 for p in pnls),
        "loss_streak": _longest(p < 0 for p in pnls),
        "avg_day": mean,
        "worst_day": min(pnls),
        "max_drawdown": drawdown,
        "return_drawdown": total / abs(drawdown) if drawdown else None,
        "sharpe": mean / sd * math.sqrt(252) if sd else None,
    }


def _by_period(rows, width: int) -> dict[str, float]:
    parts: dict[str, list[float]] = {}
    for day, pnl in rows:
        parts.setdefault(day[:width], []).append(pnl)
    return {k: math.fsum(v) for k, v in sorted(parts.items())}


def _group(rows) -> dict:
    """Added-up totals for a set of strategies, 1 unit of each. Not a portfolio result."""
    months = _by_period(rows, 7)
    best, worst = max(months, key=months.get), min(months, key=months.get)
    return {
        "total": math.fsum(p for _, p in rows),
        "months": months,
        "years": _by_period(rows, 4),
        "best_month": {"month": best, "total": months[best]},
        "worst_month": {"month": worst, "total": months[worst]},
    }


def comparison(snapshot: dict) -> dict:
    """What the tab shows, from a validated snapshot."""
    daily = snapshot["daily"]
    out = []
    for s in snapshot["strategies"]:
        rows = daily[s["strategy"]]
        pnls = [p for _, p in rows]
        through, expected = s["checked_through"], snapshot["expected_through"]
        out.append({
            **s, "behind": None if through is None or expected is None else through < expected,
            "flag": FLAGS.get(s["strategy"]),
            "stats": stats(pnls), "months": _by_period(rows, 7), "years": _by_period(rows, 4),
            "equity": {"dates": [d for d, _ in rows], "values": equity(pnls)},
        })
    groups = {"All": _group([r for rows in daily.values() for r in rows])}
    for u in UNDERLYINGS:
        groups[u] = _group([r for k, rows in daily.items() if STRATEGIES[k] == u for r in rows])
    return {
        "status": "published",
        "published_at": snapshot["published_at"],
        "data_through": snapshot["data_through"],
        "expected_through": snapshot["expected_through"],
        "underlyings": list(UNDERLYINGS),
        "strategies": out,
        "groups": groups,
    }


# --- serving --------------------------------------------------------------------------

_cache: dict = {"key": None, "value": None}


def _read(path: Path) -> dict:
    """The snapshot, checked again: a file copied by hand gets no more trust than a source."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise InvalidData("unknown snapshot version")
    published = datetime.fromisoformat(raw["published_at"])
    if published.tzinfo is None:
        raise InvalidData("published_at has no time zone")
    # Dates are checked against the publish time, so a server clock can't reject a good file.
    return build_snapshot(
        {"rows": [{"strategy": k, "date": d, "pnl": p}
                  for k, rows in raw["daily"].items() for d, p in rows],
         "expected_through": raw.get("expected_through")},
        {"rows": raw["strategies"]}, now=published, calendar=False)


def is_stale(expected_through: str | None, now: datetime | None = None) -> bool | None:
    """True once a later session should have been published: the nightly job has stopped."""
    from app.services.market import ET, regular_session_close
    if expected_through is None:
        return None
    now = now or datetime.now(ET)
    day = date.fromisoformat(expected_through) + timedelta(days=1)
    while day <= now.astimezone(ET).date():
        close = regular_session_close(day)
        if close is not None and close + PUBLISH_GRACE <= now:
            return True
        day += timedelta(days=1)
    return False


def current() -> dict:
    """The tab's payload. A missing or unreadable snapshot is a state, never an error."""
    value = _published()
    if value["status"] != "published":
        return value
    try:
        stale = is_stale(value["expected_through"])
    except Exception:  # noqa: BLE001 - a calendar fault must not take the tab down
        logger.warning("Can't tell whether the strategy comparison is stale", exc_info=True)
        stale = None
    return {**value, "stale": stale}


def _published() -> dict:
    from app.config import get_settings

    path = snapshot_path(get_settings().history_cache_dir)
    try:
        info = path.stat()
    except FileNotFoundError:
        return {"status": "not_published",
                "detail": "No strategy comparison has been published on this server yet."}
    except OSError:
        logger.warning("Strategy comparison snapshot can't be opened", exc_info=True)
        return {"status": "unreadable", "detail": "The published comparison can't be read."}
    key = (str(path), info.st_mtime_ns, info.st_size, info.st_ino)
    if _cache["key"] == key:
        return _cache["value"]
    try:
        value = comparison(_read(path))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):   # InvalidData too
        logger.warning("Strategy comparison snapshot is not usable", exc_info=True)
        return {"status": "unreadable", "detail": "The published comparison can't be read. Publish it again."}
    _cache.update(key=key, value=value)
    return value
