"""Read the saved SPY iron fly research summary and its published attachments."""

import csv
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
import logging
import math
from pathlib import Path
import re

from app.config import get_settings
from app.services import bundled_backtests
from app.services.alpaca_option_costs import COST_MODEL
from app.services.backtest_equity import COST_FIELDS, BacktestEquity
from app.strategies.xsp_iron_fly import calendar

KEY = "spy_iron_fly"
REPORT_ID = "research-iron-fly"
LABEL = "Archive · SPY 0DTE iron fly research scenarios"
PERIOD_ID = "iron-fly-alpaca-zero-spread"
PERIOD_START = date(2024, 2, 1)
INITIAL_EQUITY = 5_000
PERIOD_CSV = "SPY_iron_fly_zero_spread.csv"
LEGACY_FIELDS = ("date", "contracts", "wing_width", "stop_multiple", "full_bid_ask_spread", *COST_FIELDS)
# Strikes and leg prices behind each priced day (blank on entry gaps and on rows
# published before these columns existed). See scripts.spy_research_days.fly_detail.
DETAIL_FIELDS = ("spot_entry", "spot_close", "body_strike", "call_wing_strike", "put_wing_strike",
                 "short_call_entry", "short_put_entry", "long_call_entry", "long_put_entry",
                 "long_call_source", "long_put_source",
                 "short_call_exit", "short_put_exit", "long_call_exit", "long_put_exit",
                 "short_call_exit_method", "short_put_exit_method")
DAILY_FIELDS = (*LEGACY_FIELDS, *DETAIL_FIELDS)
ACCEPTED_HEADERS = (DAILY_FIELDS, LEGACY_FIELDS)
DAILY_SETTINGS = ("10", "1.5", "0")
METHOD = ("One SPY 0DTE iron fly per trade, with $10 wings and a stop at 1.5× the entry price of each "
          "short leg. Entries use historical minute VWAP around 09:45 ET, with modeled prices for missing "
          "wings and zero modeled bid–ask spread. Open legs are valued at intrinsic value at expiration.")
_METRICS = ("total_pnl", "avg_day", "median_day", "win_rate_pct", "std_day", "sharpe",
            "max_drawdown", "best_day", "worst_day")
_FILES = {
    "summary.txt": ("results/summary.txt", "Full research summary"),
    **{f"daily_pnl_W{w}.csv": (f"results/daily_pnl_W{w}.csv",
                                f"${w} wings · $0.02 half-spread · daily CSV") for w in (10, 5, 3)},
    "SPY_IronFly_Backtest_Report.pdf": ("SPY_IronFly_Backtest_Report.pdf", "Backtest PDF · through Nov 18, 2026"),
    "SPY_IronFly_5K_Report.pdf": ("results/SPY_IronFly_5K_Report.pdf",
                                   "$5,000 funded-account PDF · through Nov 18, 2026"),
}
logger = logging.getLogger("trading.backtest_reports")


def file_path(filename: str) -> Path | None:
    entry = _FILES.get(filename)
    return _copied_file(entry[0]) if entry else None


def _copied_file(relative_path: str) -> Path | None:
    root = Path(get_settings().history_cache_dir) / "spy_iron_fly_research"
    path = (root / relative_path).resolve()
    return path if path.is_relative_to(root.resolve()) and path.is_file() else None


@lru_cache(maxsize=4)
def _parse(path: Path, version: tuple[int, int, int]) -> dict:
    # Source summary contains the saved, rounded metrics for every half-spread.
    # The daily CSVs are a separate export at the researcher's base half-spread.
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("SPY 0DTE ATM IRON FLY"):
        raise ValueError("Unexpected research title")
    header = re.fullmatch(r"Days traded:\s*(\d+)\s+Period:\s*([\d-]+) -> ([\d-]+)", lines[1])
    if not header:
        raise ValueError("Missing research period")
    count, start, end = header.groups()
    if int(count) <= 0 or date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("Invalid research period")
    width = None
    scenarios = []
    for line in lines[2:]:
        if title := re.match(r"=== Wing width \$(\d+)\b", line):
            width = int(title[1])
            continue
        if line.startswith(("===", "Wing entry source")):
            width = None
        if width is None or "|" not in line or line.lstrip().startswith("mode "):
            continue
        setting, *cells = line.split("|")
        mode, spread = setting.split()
        metrics = {k: float(v.replace(",", "")) for k, v in zip(_METRICS, cells, strict=True)}
        if math.isnan(metrics["sharpe"]):
            metrics["sharpe"] = None  # research outputs 'nan' for a flat series
        half_spread = float(spread)
        if not math.isfinite(half_spread) or any(
            value is not None and not math.isfinite(value) for value in metrics.values()
        ):
            raise ValueError("Invalid research metrics")
        scenarios.append({"wing_width": width, "mode": mode, "half_spread": half_spread, **metrics})
    if not scenarios:
        raise ValueError("Missing research scenarios")
    return {"id": REPORT_ID, "kind": "research", "label": LABEL, "start": start, "end": end,
            "days_traded": int(count), "scenarios": scenarios}


def read() -> dict | None:
    path = file_path("summary.txt")
    if path is None:
        return None
    try:
        stat = path.stat()
        return _parse(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except (IndexError, OSError, ValueError):
        logger.warning("Unreadable SPY research summary at %s", path)
        return None


def downloads() -> list[dict]:
    base = f"/api/strategies/{KEY}/backtest/reports/{REPORT_ID}/files"
    return [{"filename": name, "label": label, "url": f"{base}/{name}"}
            for name, (_, label) in _FILES.items() if file_path(name) is not None]


def daily_csv_path() -> Path:
    return Path(get_settings().history_cache_dir) / KEY / "daily_alpaca_zero_spread.csv"


def bundled_csv_path() -> Path:
    return bundled_backtests.bundled_csv_path(KEY)


@lru_cache(maxsize=4)
def _period(path: Path, version: tuple[int, int, int]) -> dict:
    sessions = []
    observed = set()
    gaps = set()
    last_day = PERIOD_START - timedelta(days=1)
    wins = 0
    equity = BacktestEquity(INITIAL_EQUITY)
    expected = tuple(map(Decimal, DAILY_SETTINGS))
    with path.open(newline="", encoding="utf-8") as data:
        reader = csv.DictReader(data)
        if tuple(reader.fieldnames or ()) not in ACCEPTED_HEADERS:
            raise ValueError("Unexpected SPY daily CSV columns")
        for row in reader:
            day = date.fromisoformat(row["date"])
            # New dates come from the broker's exchange calendar, which can extend
            # beyond the years configured for the paper strategy.
            if (None in row or any(value is None for value in row.values())
                    or day <= last_day or day.weekday() >= 5
                    or (calendar.calendar_configured(day) and not calendar.is_trading_day(day))
                    or tuple(Decimal(row[k]) for k in ("wing_width", "stop_multiple", "full_bid_ask_spread")) != expected):
                raise ValueError("Unexpected session or scenario in the SPY research export")
            observed.add(day)
            last_day = day
            if row["contracts"] == "0" and not any(row[k] for k in COST_FIELDS):
                if any(row.get(k) for k in DETAIL_FIELDS):
                    raise ValueError("Leg detail on an SPY entry gap")
                gaps.add(day)
                continue
            if row["contracts"] != "1":
                raise ValueError("Invalid trade in the SPY daily export")
            fly_legs(row)  # validates leg detail against the day's gross P&L
            pnl = equity.add_trade(day, row)
            sessions.append({"date": day.isoformat(), "pnl": float(pnl)})
            wins += int(pnl > 0)
    if not observed:
        raise ValueError("Empty research export")
    days = (PERIOD_START + timedelta(days=i) for i in range((last_day - PERIOD_START).days + 1))
    gaps.update(day for day in days if calendar.is_trading_day(day) and day not in observed)
    summary = {
        "trades": len(sessions), "wins": wins, "win_rate_pct": round(100 * wins / len(sessions), 2) if sessions else None,
        "total_pnl": float(round(equity.net_pnl, 2)), "max_drawdown": float(round(equity.max_drawdown, 2)),
    }
    download = {
        "filename": PERIOD_CSV, "label": "Download daily results (CSV)",
        "url": f"/api/strategies/{KEY}/backtest/reports/{PERIOD_ID}/files/{PERIOD_CSV}",
    }
    return {
        "id": PERIOD_ID, "kind": "research-period", "label": "SPY · Daily backtest (zero spread)", "method": METHOD,
        "start": PERIOD_START.isoformat(), "end": last_day.isoformat(), "missing_dates": sorted(d.isoformat() for d in gaps),
        "summary": summary, "performance": equity.performance(last_day), "costs": equity.costs(), "cost_model": COST_MODEL,
        "sessions": sessions, "downloads": [download],
    }


_SOURCES = {"market", "model"}
_EXIT_METHODS = {"stop", "expiry"}


def fly_legs(row: dict) -> list[dict] | None:
    """The four legs of one priced day, or None when the row has no leg detail.

    Raises ValueError when the detail is partial or does not reproduce the row's
    gross P&L: 100 x (short entries - short exits - wing entries + wing exits)."""
    values = [row.get(k) or "" for k in DETAIL_FIELDS]
    if not any(values):
        return None
    if not all(values):
        raise ValueError("Partial SPY leg detail")
    num = {k: Decimal(row[k]) for k in DETAIL_FIELDS
           if not k.endswith(("_source", "_method"))}
    if not all(v.is_finite() for v in num.values()):
        raise ValueError("Invalid SPY leg detail")
    body = num["body_strike"]
    if (num["call_wing_strike"] != body + 10 or num["put_wing_strike"] != body - 10
            or {row["long_call_source"], row["long_put_source"]} - _SOURCES
            or {row["short_call_exit_method"], row["short_put_exit_method"]} - _EXIT_METHODS):
        raise ValueError("Inconsistent SPY leg detail")
    gross = 100 * sum(num[f"short_{n}_entry"] - num[f"short_{n}_exit"]
                      - num[f"long_{n}_entry"] + num[f"long_{n}_exit"] for n in ("call", "put"))
    if gross != Decimal(row["gross_pnl_usd"]):
        raise ValueError("SPY leg detail does not reproduce gross P&L")
    legs = []
    for name, right in (("call", "C"), ("put", "P")):
        legs.append({"role": f"short_{name}", "action": "sell", "right": right, "strike": float(body),
                     "entry": float(num[f"short_{name}_entry"]), "exit": float(num[f"short_{name}_exit"]),
                     "exit_method": row[f"short_{name}_exit_method"], "entry_source": "market"})
        legs.append({"role": f"long_{name}", "action": "buy", "right": right,
                     "strike": float(num[f"{name}_wing_strike"]),
                     "entry": float(num[f"long_{name}_entry"]), "exit": float(num[f"long_{name}_exit"]),
                     "exit_method": "expiry", "entry_source": row[f"long_{name}_source"]})
    return legs


@lru_cache(maxsize=4)
def _rows(path: Path, version: tuple[int, int, int]) -> dict[str, dict]:
    with path.open(newline="", encoding="utf-8") as data:
        return {row["date"]: row for row in csv.DictReader(data)}


def _rows_of(path: Path) -> dict[str, dict]:
    stat = path.stat()
    return _rows(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))


def _trade(row: dict, legs: list[dict] | None) -> dict:
    if row["contracts"] == "0" and not row["net_pnl_usd"]:
        return {"status": "no_entry", "contracts": 0}
    out = {"status": "traded", "contracts": int(row["contracts"]),
           "wing_width": float(row["wing_width"]), "stop_multiple": float(row["stop_multiple"]),
           **{k.removesuffix("_usd"): float(row[k]) for k in COST_FIELDS}, "legs": legs}
    if legs:
        out.update(spot_entry=float(row["spot_entry"]), spot_close=float(row["spot_close"]))
    return out


def trades() -> dict[str, dict] | None:
    """Per-day trade detail for the selected daily backtest, keyed by ISO date.

    The runtime export usually outlives the bundled snapshot but its older rows may
    predate the leg columns, so a day without detail borrows it from the other file
    when that file prices the same day to the same gross and net P&L."""
    source = _daily_source()
    if source is None:
        return None
    selected = source[0]
    others = []
    for path in (daily_csv_path(), bundled_csv_path()):
        if path != selected:
            try:
                load_daily_csv(path)  # only borrow from an export that validates
                others.append(_rows_of(path))
            except (OSError, ValueError, TypeError, KeyError, ArithmeticError, csv.Error):
                continue
    out = {}
    for day, row in _rows_of(selected).items():
        legs = fly_legs(row)
        if legs is None and row["net_pnl_usd"]:
            for other in others:
                twin = other.get(day)
                if twin and all(twin[k] and Decimal(twin[k]) == Decimal(row[k])
                                for k in ("gross_pnl_usd", "net_pnl_usd")):
                    legs = fly_legs(twin)
                    if legs:
                        row = {**row, **{k: twin[k] for k in DETAIL_FIELDS}}
                        break
        out[day] = _trade(row, legs)
    return out


def load_daily_csv(path: Path) -> dict:
    stat = path.stat()
    return _period(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))


def _daily_source() -> tuple[Path, dict] | None:
    return bundled_backtests.select_daily_csv(daily_csv_path(), bundled_csv_path(), load_daily_csv)


def period_csv() -> Path | None:
    source = _daily_source()
    return source[0] if source is not None else None


def read_period() -> dict | None:
    source = _daily_source()
    return source[1] if source is not None else None
