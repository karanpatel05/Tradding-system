"""The saved full XSP backtest served through the shared backtest-report endpoints."""
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app

BASE = "/api/strategies/xsp_iron_fly/backtest/reports"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    return tmp_path


def _summary(**extra):
    return {
        "schema": 1,
        "period": {"first": "2023-12-04", "last": "2026-12-02",
                   "first_traded": "2024-03-07", "last_traded": "2026-12-02"},
        "headline": {"total_pnl": 87.0, "max_drawdown": -5408.7, "fees": 1720.4,
                     "equity_5k": {"start": 5000.0, "end": 245.05, "return_pct": -95.1,
                                   "min_equity": 126.85, "equity_skipped_days": 296,
                                   "traded_days": 298, "first_equity_skip": "2024-12-02"}},
        "per_fly_cumulative": [{"date": "2024-03-07", "pnl": 4.75, "cum": 4.75},
                               {"date": "2024-03-08", "pnl": -10.0, "cum": -5.25}],
        "equity_curve_5k": [{"date": "2024-03-07", "equity": 5004.75},
                            {"date": "2024-03-08", "equity": 2502.375}],
        "missing_dates": ["2023-12-04", "2024-03-15"],
        "skipped_dates": ["2024-07-03"],
        "matrix": [{"label": "x", "headline": True}],
        "files": {"days_csv": "xsp_full_backtest_days.csv",
                  "trades_json": "xsp_full_backtest_trades.json"},
        **extra,
    }


def _write(cache, summary=None, trades=None, csv="date,pnl\n2024-03-07,4.75\n"):
    d = cache / "xsp_full_bt"
    d.mkdir()
    (d / "summary.json").write_text(json.dumps(summary or _summary()))
    if trades is not None:
        (d / "xsp_full_backtest_trades.json").write_text(json.dumps(trades))
    if csv is not None:
        (d / "xsp_full_backtest_days.csv").write_text(csv)


def test_absent_folder_lists_nothing(cache):
    client = TestClient(app)
    assert client.get(BASE).json()["reports"] == []
    assert client.get(f"{BASE}/full-backtest").status_code == 404
    assert client.get(f"{BASE}/full-backtest/trades").status_code == 404


def test_listed_and_shaped_like_a_daily_report(cache):
    _write(cache)
    client = TestClient(app)
    assert client.get(BASE).json()["reports"] == [{
        "id": "full-backtest", "kind": "full-backtest",
        "label": "Full backtest · Alpaca XSP option data (2024-03-07 to 2026-12-02)",
        "start": "2024-03-07", "end": "2026-12-02"}]
    r = client.get(f"{BASE}/full-backtest").json()
    assert (r["start"], r["end"]) == ("2024-03-07", "2026-12-02")
    assert r["sessions"] == [{"date": "2024-03-07", "pnl": 4.75}, {"date": "2024-03-08", "pnl": -10.0}]
    assert r["missing_dates"] == ["2024-03-15"]          # the pre-first-trade gap stays out
    assert r["skipped_dates"] == ["2024-07-03"]
    assert r["summary"] == {"trades": 2, "wins": 1, "win_rate_pct": 50.0,
                            "total_pnl": 87.0, "max_drawdown": -5408.7}
    # QQQ's basis: one fly on a fixed $5,000 account.
    assert r["performance"] == {"initial_equity": 5000.0, "ending_equity": 4994.75,
                                "total_return_pct": -0.1, "max_drawdown_pct": -0.2,
                                "ytd_year": 2024, "ytd_pnl": -5.25}
    # The compounding $5,000 account is its own view.
    assert r["account_5k"] == {"start": 5000.0, "end": 245.05, "return_pct": -95.1,
                               "max_drawdown_pct": -50.0, "min_equity": 126.85,
                               "min_equity_date": "2024-03-08", "equity_skipped_days": 296,
                               "traded_days": 298, "first_equity_skip": "2024-12-02"}
    assert r["costs"] == {"gross_pnl": 1807.4, "commissions": 0.0, "fees": 1720.4, "net_pnl": 87.0}
    assert r["cost_model"]["schedule_date"] == "2026-12-07"   # measured basis (ADR-0012)
    assert set(r["cost_model"]) == {"schedule_date", "source_url", "description"}
    assert r["method"].startswith("One XSP 0DTE iron fly per day from 2024-03-07 to 2026-12-02")
    assert r["matrix"] == [{"label": "x", "headline": True}]      # XSP panels pass through
    assert r["downloads"][0]["url"] == f"{BASE}/full-backtest/files/xsp_full_backtest_days.csv"


def test_trades_and_csv_download(cache):
    legs = [{"role": "short_call", "action": "sell", "right": "C", "strike": 513.0, "qty": 1,
             "entry": 1.235, "exit": 1.945, "exit_method": "stop", "entry_source": "market"}]
    _write(cache, trades={"2024-03-07": {"spot_entry": 513.37, "spot_close": 515.736,
                                         "gross_pnl": 7.5, "fees": 2.75, "net_pnl": 4.75, "legs": legs}})
    client = TestClient(app)
    day = client.get(f"{BASE}/full-backtest/trades").json()["trades"]["2024-03-07"]
    assert (day["status"], day["contracts"], day["net_pnl"]) == ("traded", 1, 4.75)
    assert day["legs"] == legs
    csv = client.get(f"{BASE}/full-backtest/files/xsp_full_backtest_days.csv")
    assert csv.status_code == 200 and csv.text.startswith("date,pnl")
    assert client.get(f"{BASE}/full-backtest/files/summary.json").status_code == 404


def test_unknown_schema_is_not_listed(cache):
    _write(cache, summary=_summary(schema=2))
    assert TestClient(app).get(BASE).json()["reports"] == []


def test_spy_does_not_get_the_xsp_report(cache):
    _write(cache)
    ids = [r["id"] for r in TestClient(app).get("/api/strategies/spy_iron_fly/backtest/reports").json()["reports"]]
    assert "full-backtest" not in ids
