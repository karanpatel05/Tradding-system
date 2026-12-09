"""Serve the trading system's daily QQQ first-hour credit spread backtest."""

import csv
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from app.config import get_settings
from app.services import bundled_backtests
from app.services.alpaca_option_costs import QQQ_COST_MODEL as COST_MODEL
from app.services.backtest_equity import COST_FIELDS, BacktestEquity
from app.strategies.iron_fly import calendar

KEY = "qqq_credit_spread"
REPORT_ID = "first-hour-alpaca-zero-spread"
PERIOD_START = date(2024, 2, 1)
INITIAL_EQUITY = 1_000
FILENAME = "QQQ_first_hour_zero_spread.csv"
DAILY_FIELDS = ("date", "status", "side", "short_strike", "long_strike", "entry_credit",
                "exit_debit", "exit_method", *COST_FIELDS, "reason")
METHOD = ("One QQQ 0DTE $1 spread per trade. A green first hour sells a put spread and a red first hour "
          "sells a call spread. Entry uses the first paired option minute closes after 10:30 ET through "
          "10:40 ET, with a $0.02 minimum credit and zero modeled bid–ask spread. At 15:50 ET, or 12:50 ET on "
          "half days, it uses the latest paired closes from the preceding two minutes. If those prices "
          "are missing or inconsistent, it estimates intrinsic value using a QQQ close up to 15 minutes old.")

def daily_csv_path() -> Path:
    return Path(get_settings().history_cache_dir) / KEY / "daily_alpaca_zero_spread.csv"


def bundled_csv_path() -> Path:
    return bundled_backtests.bundled_csv_path(KEY)


def _amount(row: dict, key: str) -> Decimal:
    value = Decimal(row[key])
    if not value.is_finite():
        raise ValueError(f"Invalid {key} in QQQ export")
    return value


@lru_cache(maxsize=4)
def _parse(path: Path, version: tuple[int, int, int]) -> dict:
    last = None
    observed = set()
    sessions = []
    excluded = {"skipped": [], "missing": [], "unresolved": []}
    equity = BacktestEquity(INITIAL_EQUITY)
    wins = intrinsic_exits = 0
    with path.open(newline="", encoding="utf-8") as data:
        reader = csv.DictReader(data)
        if tuple(reader.fieldnames or ()) != DAILY_FIELDS:
            raise ValueError("Unexpected QQQ daily CSV columns")
        for row in reader:
            day = date.fromisoformat(row["date"])
            if (None in row or any(value is None for value in row.values())
                    or day < PERIOD_START or (last is not None and day <= last) or day.weekday() >= 5
                    or (calendar.calendar_configured(day) and not calendar.is_trading_day(day))):
                raise ValueError("Invalid QQQ session or row")
            observed.add(day)
            last = day
            status = row["status"]
            if status in ("traded", "unresolved"):
                width = _amount(row, "short_strike") - _amount(row, "long_strike")
                credit = _amount(row, "entry_credit")
                if ((row["side"], width) not in {("put", 1), ("call", -1)}
                        or not Decimal("0.02") <= credit < 1):
                    raise ValueError("Invalid QQQ spread entry")
            if status in excluded:
                if any(row[k] for k in COST_FIELDS) or row["exit_method"] or row["exit_debit"] or not row["reason"]:
                    raise ValueError("Unexpected result or missing reason for excluded session")
                excluded[status].append(row["date"])
                continue
            if status != "traded":
                raise ValueError("Unknown QQQ backtest status")
            debit = _amount(row, "exit_debit")
            if row["exit_method"] not in {"bar", "intrinsic"} or not 0 <= debit <= 1:
                raise ValueError("Inconsistent QQQ trade")
            pnl = equity.add_trade(day, row, expected_gross=(credit - debit) * 100)
            intrinsic_exits += int(row["exit_method"] == "intrinsic")
            sessions.append({"date": row["date"], "pnl": float(pnl)})
            wins += int(pnl > 0)
    if last is None:
        raise ValueError("Empty QQQ export")
    days = (PERIOD_START + timedelta(days=i) for i in range((last - PERIOD_START).days + 1))
    excluded["missing"].extend(day.isoformat() for day in days if calendar.is_trading_day(day) and day not in observed)
    excluded["missing"].sort()
    count = len(sessions)
    return {
        "id": REPORT_ID, "kind": "daily-backtest", "label": "QQQ · Daily backtest (zero spread)",
        "start": PERIOD_START.isoformat(), "end": last.isoformat(), "method": METHOD,
        "sessions": sessions, "missing_dates": excluded["missing"], "skipped_dates": excluded["skipped"],
        "unresolved_dates": excluded["unresolved"], "intrinsic_exits": intrinsic_exits,
        "summary": {"trades": count, "wins": wins, "win_rate_pct": round(100 * wins / count, 2) if count else None,
                    "total_pnl": float(round(equity.net_pnl, 2)), "max_drawdown": float(round(equity.max_drawdown, 2))},
        "costs": equity.costs(), "cost_model": COST_MODEL,
        "performance": equity.performance(last, unresolved_dates=excluded["unresolved"]),
        "downloads": [{"filename": FILENAME, "label": "Download daily results (CSV)",
                       "url": f"/api/strategies/{KEY}/backtest/reports/{REPORT_ID}/files/{FILENAME}"}],
    }


def _num(value: str) -> float | None:
    return float(value) if value else None


def trades() -> dict[str, dict] | None:
    """Per-day spread detail for the selected daily backtest, keyed by ISO date.
    Credit and debit are per share; P&L and costs are dollars for one spread."""
    path = report_csv()
    if path is None:
        return None
    out = {}
    with path.open(newline="", encoding="utf-8") as data:
        for row in csv.DictReader(data):
            out[row["date"]] = {
                "status": row["status"], "side": row["side"] or None,
                "short_strike": _num(row["short_strike"]), "long_strike": _num(row["long_strike"]),
                "entry_credit": _num(row["entry_credit"]), "exit_debit": _num(row["exit_debit"]),
                "exit_method": row["exit_method"] or None,
                **{k.removesuffix("_usd"): _num(row[k]) for k in COST_FIELDS},
                "reason": row["reason"] or None,
            }
    return out


def load_daily_csv(path: Path) -> dict:
    stat = path.stat()
    return _parse(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))


def _selected_daily_csv() -> tuple[Path, dict] | None:
    return bundled_backtests.select_daily_csv(daily_csv_path(), bundled_csv_path(), load_daily_csv)


def read() -> dict | None:
    selected = _selected_daily_csv()
    return selected[1] if selected else None


def report_csv() -> Path | None:
    selected = _selected_daily_csv()
    return selected[0] if selected else None
