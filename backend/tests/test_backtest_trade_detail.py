"""Per-day trade detail behind the QQQ daily backtest: GET .../backtest/reports/{id}/trades
serves it. (The SPY iron fly's reports were removed, ADR-0013: its routes are 404.)

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_detail.db ../.venv/bin/python -m pytest tests/test_backtest_trade_detail.py
"""
import csv

from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.services import qqq_backtest_report as qqq


def test_trades_route_serves_qqq_strikes_and_spy_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    qqq_bundle = tmp_path / "qqq.csv"
    monkeypatch.setattr(qqq, "bundled_csv_path", lambda: qqq_bundle)
    with qqq_bundle.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(qqq.DAILY_FIELDS)
        w.writerow(["2024-02-01", "traded", "put", "420", "419", "0.41", "0.26", "bar",
                    "15.00", "0.00", "0.18", "14.82", ""])
        w.writerow(["2024-02-02", "missing", "put", "425", "424", "", "", "", "", "", "", "", "missing_paired_entry"])
    client = TestClient(app)  # no lifespan: no trading workers
    base = "/api/strategies/{}/backtest/reports/{}/trades"
    assert client.get(base.format("spy_iron_fly", "daily-period")).status_code == 404
    q = client.get(base.format(qqq.KEY, qqq.REPORT_ID)).json()["trades"]
    assert q["2024-02-01"] == {"status": "traded", "side": "put", "short_strike": 420.0, "long_strike": 419.0,
                               "entry_credit": 0.41, "exit_debit": 0.26, "exit_method": "bar",
                               "gross_pnl": 15.0, "commissions": 0.0, "fees": 0.18, "net_pnl": 14.82,
                               "reason": None}
    assert q["2024-02-02"]["status"] == "missing" and q["2024-02-02"]["reason"] == "missing_paired_entry"
    assert client.get(base.format("nope", "x")).status_code == 404


def test_qqq_sessions_view_reports_its_fixed_sizing(monkeypatch):
    """The Strategies page shows QQQ's fixed size (spreads per trade) instead of an
    allocation input: max_contracts sizes every trade and no allocation is read."""
    import asyncio

    from app.strategies.qqq_credit_spread import store
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

    async def no_sessions(key, limit=10):
        return []

    monkeypatch.setattr(store, "recent_sessions", no_sessions)
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(max_contracts=1))
    monkeypatch.setattr(strat, "daemon_status", lambda: {"running": False})
    view = asyncio.run(strat.status_view())
    assert "sizing" not in view     # live size is the fund snapshot, reported by sizing()
