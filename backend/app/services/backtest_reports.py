"""Read saved options backtests from the historical data cache: QQQ's daily report and
XSP's full backtest. (The SPY iron fly's reports were removed with it, ADR-0013.)"""

from pathlib import Path

from app.services import qqq_backtest_report as qqq
from app.services import xsp_full_backtest as xsp_full


def _daily_metadata(report: dict) -> dict:
    return {k: report[k] for k in ("id", "kind", "label", "start", "end")}


def has_reports(key: str) -> bool:
    if key == qqq.KEY:
        return qqq.read() is not None
    if key == xsp_full.KEY:
        return xsp_full.read() is not None
    return False


def list_reports(key: str) -> list[dict]:
    if key == qqq.KEY:
        source = qqq.read()
        return [_daily_metadata(source)] if source is not None else []
    if key == xsp_full.KEY and (full := xsp_full.read()) is not None:
        return [xsp_full.metadata(full)]
    return []


def get_report(key: str, report_id: str) -> dict | None:
    if key == qqq.KEY and report_id == qqq.REPORT_ID:
        return qqq.read()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.read()
    return None


def report_trades(key: str, report_id: str) -> dict[str, dict] | None:
    """Per-day trade detail for a daily backtest (strikes, entry/exit prices, costs)."""
    if key == qqq.KEY and report_id == qqq.REPORT_ID:
        return qqq.trades()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.trades()
    return None


def report_file(key: str, report_id: str, filename: str) -> Path | None:
    if key == qqq.KEY and report_id == qqq.REPORT_ID and filename == qqq.FILENAME:
        return qqq.report_csv()
    if key == xsp_full.KEY and report_id == xsp_full.REPORT_ID:
        return xsp_full.file_path(filename)
    return None
