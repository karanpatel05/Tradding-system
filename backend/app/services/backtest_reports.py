"""Read saved options backtests and completed replays from the historical data cache."""

from datetime import date
from functools import lru_cache
import logging
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import get_settings
from app.services import qqq_backtest_report as qqq
from app.services import spy_research_report as research
from app.services import xsp_full_backtest as xsp_full

logger = logging.getLogger("trading.backtest_reports")

# Only completed replay artifacts are public. Raw option data and the equity
# backtester's strategy slots share this cache and have different meanings.
SPY_SOURCE = "Alpaca SPY SIP and eligible single-leg SPY 0DTE option trades"
_CATALOG = {
    "spy_iron_fly": {"alpaca-prints": ("Archive · SPY option prints with modeled spreads", "spy_bt_alpaca/results_5m.json")},
}


class _ReplayModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class _Session(_ReplayModel):
    date: date
    status: str
    pnl: float | None
    contracts: int
    fees: float
    reason: str = ""
    data_gap: bool = False
    stops: list[str] = Field(default_factory=list)
    body: float | None = None
    net_credit: float | None = None
    settlement: float | None = None


class _Aggregate(_ReplayModel):
    sessions: int
    traded: int
    total_pnl: float | None
    win_rate: float | None
    max_drawdown: float | None
    fees: float | None
    unresolved: int = 0
    best_day: float | None = None
    worst_day: float | None = None
    mean_pnl: float | None = None
    avg_win: float | None = None
    avg_loss: float | None = None
    rule_skips: dict[str, str] = Field(default_factory=dict)
    data_gap_skips: dict[str, str] = Field(default_factory=dict)


class _Scenario(_ReplayModel):
    aggregate: _Aggregate
    sessions: list[_Session]


class _Report(_ReplayModel):
    basis: str
    bars_minutes: int = Field(gt=0)
    days: list[date] = Field(min_length=1)
    params: dict[str, str | bool | int | float | None]
    by_width: dict[Annotated[str, Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")], _Scenario] = Field(min_length=1)


@lru_cache(maxsize=16)
def _parse(key: str, path: Path, version: tuple[int, int, int]) -> _Report | None:
    # version invalidates this parsed copy when a report is replaced or rewritten.
    report = _Report.model_validate_json(path.read_bytes())
    if report.params.get("ticker") != "SPY":
        return None
    if key == "spy_iron_fly" and (report.params.get("replay_source") != SPY_SOURCE
                                  or report.params.get("close_before_settlement") is not True
                                  or report.params.get("flatten_minutes_before_close") != 30):
        return None
    return report


def _read(key: str, relative_path: str) -> _Report | None:
    path = Path(get_settings().history_cache_dir) / relative_path
    try:
        stat = path.stat()
        return _parse(key, path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except FileNotFoundError:
        return None
    except (OSError, ValidationError):
        logger.warning("Unreadable saved backtest report at %s", path)
        return None


def _metadata(report_id: str, label: str, report: _Report) -> dict:
    return {"id": report_id, "label": label, "start": min(report.days).isoformat(),
            "end": max(report.days).isoformat(), "bars_minutes": report.bars_minutes}


def _daily_metadata(report: dict) -> dict:
    return {k: report[k] for k in ("id", "kind", "label", "start", "end")}


def has_reports(key: str) -> bool:
    if key == qqq.KEY:
        return qqq.read() is not None
    if key == research.KEY and (research.read_period() or research.read()):
        return True
    if key == xsp_full.KEY and xsp_full.read() is not None:
        return True
    return any(_read(key, path) is not None for _, path in _CATALOG.get(key, {}).values())


def list_reports(key: str) -> list[dict]:
    if key == qqq.KEY:
        source = qqq.read()
        return [_daily_metadata(source)] if source is not None else []
    reports = []
    if key == xsp_full.KEY and (full := xsp_full.read()) is not None:
        reports.append(xsp_full.metadata(full))
    if key == research.KEY:
        for source in (research.read_period(), research.read()):
            if source is not None:
                reports.append(_daily_metadata(source))
    for report_id, (label, path) in _CATALOG.get(key, {}).items():
        report = _read(key, path)
        if report is not None:
            reports.append(_metadata(report_id, label, report))
    return reports


def get_report(key: str, report_id: str) -> dict | None:
    if key == qqq.KEY and report_id == qqq.REPORT_ID:
        return qqq.read()
    if key == research.KEY and report_id == research.PERIOD_ID:
        return research.read_period()
    if key == research.KEY and report_id == research.REPORT_ID:
        source = research.read()
        return {**source, "downloads": research.downloads()} if source is not None else None
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.read()
    catalog = _CATALOG.get(key, {})
    if report_id not in catalog:
        return None
    label, path = catalog[report_id]
    report = _read(key, path)
    if report is None:
        return None
    return {**_metadata(report_id, label, report), **report.model_dump(mode="json", exclude_unset=True)}


def report_trades(key: str, report_id: str) -> dict[str, dict] | None:
    """Per-day trade detail for a daily backtest (strikes, entry/exit prices, costs)."""
    if key == qqq.KEY and report_id == qqq.REPORT_ID:
        return qqq.trades()
    if key == research.KEY and report_id == research.PERIOD_ID:
        return research.trades()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.trades()
    return None


def report_file(key: str, report_id: str, filename: str) -> Path | None:
    if key == qqq.KEY and report_id == qqq.REPORT_ID and filename == qqq.FILENAME:
        return qqq.report_csv()
    if key == research.KEY and report_id == research.PERIOD_ID and filename == research.PERIOD_CSV:
        return research.period_csv()
    if key == research.KEY and report_id == research.REPORT_ID and research.read() is not None:
        return research.file_path(filename)
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.file_path(filename)
    return None
