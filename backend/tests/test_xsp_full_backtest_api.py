"""Read-only serving of the saved full XSP backtest (data_cache/xsp_full_bt)."""
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app

ROOT = "/api/strategies/xsp_iron_fly/full-backtest"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    return tmp_path


def _write(cache, summary: dict, csv: str | None = "date,pnl\n2026-12-01,10\n"):
    d = cache / "xsp_full_bt"
    d.mkdir()
    (d / "summary.json").write_text(json.dumps(summary))
    if csv is not None:
        (d / "xsp_full_backtest_days.csv").write_text(csv)


def test_missing_backtest_is_404(cache):
    client = TestClient(app)
    assert client.get(ROOT).status_code == 404
    assert client.get(f"{ROOT}/days.csv").status_code == 404


def test_summary_served_as_is_with_csv_link(cache):
    summary = {"schema": 1, "headline": {"total_pnl": 87.0}, "per_year_by_spread": {"0.05": {}},
               "files": {"days_csv": "xsp_full_backtest_days.csv"}}
    _write(cache, summary)
    client = TestClient(app)
    body = client.get(ROOT).json()
    assert body["headline"] == {"total_pnl": 87.0}
    assert body["per_year_by_spread"] == {"0.05": {}}
    assert body["files"]["days_csv_url"] == f"{ROOT}/days.csv"
    r = client.get(f"{ROOT}/days.csv")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.text.startswith("date,pnl")


def test_unknown_schema_or_bad_json_is_refused(cache):
    _write(cache, {"schema": 2})
    assert TestClient(app).get(ROOT).status_code == 422
    (cache / "xsp_full_bt" / "summary.json").write_text("{not json")
    assert TestClient(app).get(ROOT).status_code == 422


def test_only_xsp_has_the_route(cache):
    assert TestClient(app).get("/api/strategies/spy_iron_fly/full-backtest").status_code == 404
