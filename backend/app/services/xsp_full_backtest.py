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
# Fixed basis (one fly a day) and the compounding account both start here (user
# 2026-12-22: $3,000; display and analysis only, no live effect). The compounding
# account's own start comes from the published summary (scripts/xsp_full_bt.py).
INITIAL_EQUITY = 3000.0

COST_MODEL = {
    "schedule_date": "2026-11-17",
    "source_url": "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf",
    "description": (
        "The backtest uses Alpaca's November 17, 2026 index option rates for every session: $0 "
        "commission, a $0.50 index-option fee, $0.015 exchange regulatory fee and $0.025 clearing fee "
        "per contract, $0 Cboe XSP fee under 10 contracts, and audit-trail and SEC fees under a cent, "
        "about $0.55 per contract per fill. Cash settlement at expiration carries no fee."
    ),
}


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


def _fixed_basis(sessions: list[dict], start: float) -> dict:
    """Performance on QQQ's basis: one fly per day on a fixed account of ``start``."""
    equity = peak = start
    worst_pct = 0.0
    annual: dict[int, float] = {}
    for s in sessions:
        equity += s["pnl"]
        peak = max(peak, equity)
        if peak > 0:
            worst_pct = min(worst_pct, (equity - peak) / peak)
        year = int(s["date"][:4])
        annual[year] = annual.get(year, 0.0) + s["pnl"]
    last_year = int(sessions[-1]["date"][:4]) if sessions else None
    return {
        "initial_equity": start,
        "ending_equity": round(equity, 2),
        "total_return_pct": round(100 * (equity - start) / start, 2),
        "max_drawdown_pct": round(100 * worst_pct, 2),
        "ytd_year": last_year,
        "ytd_pnl": round(annual.get(last_year, 0.0), 2) if last_year else None,
    }


def _method(summary: dict, start: str, end: str) -> str:
    return (f"One XSP 0DTE iron fly per day from {start} to {end}: at 09:45 ET it sells the nearest "
            "listed at-the-money call and put and buys wings 10 points away, entering at the mid. "
            "Each short has its own stop at 1.5 times its entry fill on the ask; wings are never "
            "stopped. Everything else is held to the cash settlement at the session close (4:00 pm, "
            "or 1:00 pm on a half day) at intrinsic against the official XSP value (SPX/10). Every "
            "NYSE trading day trades, half days included, with the live rules (at least 60 minutes "
            "from entry to the close). Option prices are Alpaca XSP 0DTE trade prints treated "
            "as the mid, with a modeled bid–ask width of $0.05 per leg; index prices are 5-minute XSP "
            "bars. Days without a usable print for every leg are listed as missing.")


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
    curve = summary.get("equity_curve_5k") or []
    initial = eq.get("start")
    lows = [p for p in curve if isinstance(p.get("equity"), (int, float))]
    low = min(lows, key=lambda p: p["equity"]) if lows else None
    # The compounding account (floor(equity / per) flies; per and start come from the
    # summary) is a separate view, not `performance`. The keys "equity_5k"/"account_5k"
    # are historical names kept for the frontend and old summaries, not a $5,000 start.
    account_5k = {
        "start": initial, "end": eq.get("end"), "return_pct": eq.get("return_pct"),
        "max_drawdown_pct": (_max_drawdown_pct(curve, initial)
                             if isinstance(initial, (int, float)) else None),
        "min_equity": eq.get("min_equity"), "min_equity_date": low["date"] if low else None,
        "equity_skipped_days": eq.get("equity_skipped_days"), "traded_days": eq.get("traded_days"),
        "first_equity_skip": eq.get("first_equity_skip"),
    }
    performance = _fixed_basis(sessions, INITIAL_EQUITY)
    fees = headline.get("fees")
    net = headline.get("total_pnl")
    costs = ({"gross_pnl": round(net + fees, 2), "commissions": 0.0, "fees": round(fees, 2),
              "net_pnl": round(net, 2)}
             if isinstance(fees, (int, float)) and isinstance(net, (int, float)) else None)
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
        "account_5k": account_5k,
        "costs": costs,
        "cost_model": COST_MODEL,
        "method": _method(summary, start, end),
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
