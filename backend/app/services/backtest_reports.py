"""Read saved options backtests from the historical data cache: QQQ's daily report and
XSP's full backtest. (The SPY iron fly's reports were removed with it, ADR-0013.)"""

from pathlib import Path

from app.services import qqq_backtest_report as qqq
from app.services import xsp_full_backtest as xsp_full


def _daily_metadata(report: dict) -> dict:
    return {k: report[k] for k in ("id", "kind", "label", "start", "end")}


def _qqq_series(report_id: str | None = None) -> list:
    """QQQ's daily series: hold to expiry first (the live rule, shown by the UI), then
    the previous 15:50-close series for comparison."""
    series = [qqq.hold, qqq]
    return [s for s in series if report_id is None or s.REPORT_ID == report_id]


def has_reports(key: str) -> bool:
    if key == qqq.KEY:
        return any(s.read() is not None for s in _qqq_series())
    if key == xsp_full.KEY:
        return xsp_full.read() is not None
    return False


def list_reports(key: str) -> list[dict]:
    if key == qqq.KEY:
        return [_daily_metadata(source) for s in _qqq_series() if (source := s.read()) is not None]
    if key == xsp_full.KEY and (full := xsp_full.read()) is not None:
        return [xsp_full.metadata(full)]
    return []


def get_report(key: str, report_id: str) -> dict | None:
    if key == qqq.KEY and (series := _qqq_series(report_id)):
        return series[0].read()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.read()
    return None


def report_trades(key: str, report_id: str) -> dict[str, dict] | None:
    """Per-day trade detail for a daily backtest (strikes, entry/exit prices, costs)."""
    if key == qqq.KEY and (series := _qqq_series(report_id)):
        return series[0].trades()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.trades()
    return None


def report_file(key: str, report_id: str, filename: str) -> Path | None:
    if key == qqq.KEY and (series := _qqq_series(report_id)) and filename == series[0].FILENAME:
        return series[0].report_csv()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.file_path(filename)
    return None
