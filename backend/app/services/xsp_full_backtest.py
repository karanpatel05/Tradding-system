"""The saved full XSP iron-fly backtest, served as a daily report for the Strategies screen.

The research run writes ``data_cache/xsp_full_bt/`` (summary.json schema 1, a per-day
CSV and per-day trade legs). Nothing here computes a backtest: it reshapes the summary
into the daily-report fields SPY and QQQ use (sessions, missing/skipped dates,
performance, summary) and passes the XSP-specific panels through unchanged. When the
folder is absent the report simply isn't listed.
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

logger = logging.getLogger("trading.backtest_reports")

KEY = "xsp_iron_fly"
REPORT_ID = "full-backtest"
KIND = "full-backtest"
DIRNAME = "xsp_full_bt"
SUMMARY = "summary.json"
DAYS_CSV = "xsp_full_backtest_days.csv"
TRADES_JSON = "xsp_full_backtest_trades.json"
SCHEMA = 1


def _dir() -> Path:
    return Path(get_settings().history_cache_dir) / DIRNAME


def _version(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


@lru_cache(maxsize=4)
def _load_json(path: Path, version: tuple[int, int]):
    # version invalidates the cached copy when the research run rewrites the file
    return json.loads(path.read_text())


def _json(name: str):
    path = _dir() / name
    version = _version(path)
    if version is None:
        return None
    try:
        return _load_json(path, version)
    except (OSError, ValueError):
        logger.warning("Unreadable XSP full backtest file %s", path, exc_info=True)
        return None


def _max_drawdown_pct(curve: list[dict], start: float) -> float | None:
    peak, worst = start, 0.0
    for point in curve:
        equity = point.get("equity")
        if not isinstance(equity, (int, float)):
            continue
        peak = max(peak, equity)
        if peak > 0:
            worst = min(worst, (equity - peak) / peak)
    return round(100 * worst, 2)


def read() -> dict | None:
    """The full backtest as a daily report, or None when it hasn't been written."""
    summary = _json(SUMMARY)
    if not isinstance(summary, dict) or summary.get("schema") != SCHEMA:
        return None
    period = summary.get("period") or {}
    start = period.get("first_traded") or period.get("first")
    end = period.get("last_traded") or period.get("last")
    if not start or not end:
        return None
    headline = summary.get("headline") or {}
    sessions = [{"date": p["date"], "pnl": p["pnl"]}
                for p in summary.get("per_fly_cumulative") or [] if "date" in p and "pnl" in p]
    wins = sum(1 for s in sessions if s["pnl"] > 0)
    eq = headline.get("equity_5k") or {}
    initial = eq.get("start")
    ending = eq.get("end")
    performance = {
        "initial_equity": initial,
        "ending_equity": ending,
        "total_return_pct": eq.get("return_pct"),
        "max_drawdown_pct": (_max_drawdown_pct(summary.get("equity_curve_5k") or [], initial)
                             if isinstance(initial, (int, float)) else None),
    }
    files = {**(summary.get("files") or {})}
    report = {
        **summary,
        "id": REPORT_ID,
        "kind": KIND,
        "label": f"Full backtest · Alpaca XSP option data ({start} to {end})",
        "start": start,
        "end": end,
        "sessions": sessions,
        # The shared table spans start..end; gap days before the first trade stay out.
        "missing_dates": [d for d in summary.get("missing_dates") or [] if start <= d <= end],
        "skipped_dates": [d for d in summary.get("skipped_dates") or [] if start <= d <= end],
        "performance": performance,
        "summary": {
            "trades": len(sessions),
            "wins": wins,
            "win_rate_pct": round(100 * wins / len(sessions), 2) if sessions else None,
            "total_pnl": headline.get("total_pnl"),
            "max_drawdown": headline.get("max_drawdown"),
        },
        "files": files,
    }
    if (_dir() / DAYS_CSV).is_file():
        report["downloads"] = [{
            "filename": DAYS_CSV, "label": "Per-day results (CSV)",
            "url": f"/api/strategies/{KEY}/backtest/reports/{REPORT_ID}/files/{DAYS_CSV}"}]
    return report


def metadata(report: dict) -> dict:
    return {k: report[k] for k in ("id", "kind", "label", "start", "end")}


def trades() -> dict[str, dict] | None:
    """Per-day trade legs, keyed by ISO date, in the SPY daily-report leg shape."""
    raw = _json(TRADES_JSON)
    if not isinstance(raw, dict):
        return None
    out = {}
    for day, row in raw.items():
        if not isinstance(row, dict):
            continue
        legs = row.get("legs") or []
        contracts = max((int(l.get("qty") or 0) for l in legs), default=0)
        out[day] = {"status": row.get("status", "traded"), "contracts": row.get("contracts", contracts),
                    **row}
    return out


def file_path(filename: str) -> Path | None:
    if filename != DAYS_CSV:
        return None
    path = _dir() / DAYS_CSV
    return path if path.is_file() else None
