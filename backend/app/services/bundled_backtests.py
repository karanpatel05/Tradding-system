"""Locate the published backtests shipped with the backend and later local results."""

import csv
from collections.abc import Callable
from decimal import InvalidOperation
import logging
from pathlib import Path

logger = logging.getLogger("trading.backtest_reports")
BUNDLE_DIR = Path(__file__).resolve().parents[1] / "data" / "backtests"


def bundled_csv_path(strategy: str, name: str = "daily_alpaca_zero_spread.csv") -> Path:
    return BUNDLE_DIR / strategy / name


def select_daily_csv(runtime: Path, bundled: Path, load: Callable[[Path], dict]) -> tuple[Path, dict] | None:
    """Prefer the latest valid report by session date. Local revisions win ties."""
    available = []
    for path in (runtime, bundled):
        try:
            available.append((path, load(path)))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, KeyError, InvalidOperation, csv.Error):
            logger.warning("Unreadable daily backtest at %s", path)
    return max(available, key=lambda source: source[1]["end"], default=None)
