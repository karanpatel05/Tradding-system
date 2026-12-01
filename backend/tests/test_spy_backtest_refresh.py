import csv
from datetime import date, datetime, timezone

import httpx
import pytest

from app.config import get_settings
from app.services import spy_research_report as report
from scripts import refresh_spy_backtest as job


def test_cutoff_uses_previous_new_york_date():
    assert job.previous_date(datetime(2026, 11, 28, 2, tzinfo=timezone.utc)) == date(2026, 11, 26)
    assert job.previous_date(datetime(2026, 11, 28, 6, tzinfo=timezone.utc)) == date(2026, 11, 27)


def test_holiday_catchup_retries_and_preserves_published_history(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    existing = report.daily_csv_path()
    existing.parent.mkdir(parents=True)
    with existing.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(report.LEGACY_FIELDS)
        w.writerow(("2026-11-25", "1", *report.DAILY_SETTINGS, "1032.75", "0.00", "0.23", "1032.52"))
    original = existing.read_bytes()
    friday = {"date": "2026-11-27", "open": "09:30", "close": "13:00"}
    monday = {"date": "2026-11-30", "open": "09:30", "close": "16:00"}
    def calendar(req):
        assert req.method == "GET" and req.url.path == "/v2/calendar"
        q = req.url.params
        return httpx.Response(200, json=[s for s in (friday, monday) if q["start"] <= s["date"] <= q["end"]])
    priced = []
    def price(_, session):
        priced.append(session)
        if session == friday and priced.count(friday) == 1:
            return None, "no_option_entry"
        if session == monday:
            raise RuntimeError("provider unavailable")
        return {"gross_pnl_usd": "-293.02", "commissions_usd": "0.00", "fees_usd": "0.23",
                "net_pnl_usd": "-293.250000"}, None
    monkeypatch.setattr(job, "price_session", price)
    with httpx.Client(base_url="https://calendar.test", transport=httpx.MockTransport(calendar)) as client:
        job.refresh(date(2026, 11, 26), client, None)
        active = report.daily_csv_path()
        assert active.read_bytes() == original and not priced
        job.refresh(date(2026, 11, 27), client, None)
        export = report.read_period()
        assert export["end"] == friday["date"] and export["summary"]["trades"] == 1
        assert friday["date"] in export["missing_dates"]
        job.refresh(date(2026, 11, 29), client, None)
        assert report.read_period()["summary"]["total_pnl"] == 739.27
        assert friday["date"] not in report.read_period()["missing_dates"]
        after_friday = active.read_bytes()
        job.refresh(date(2026, 11, 29), client, None)
        with pytest.raises(RuntimeError, match="provider unavailable"):
            job.refresh(date(2026, 11, 30), client, None)
        assert priced == [friday, friday, monday]
        assert active.read_bytes() == after_friday


def test_clean_system_backfills_independently_of_old_spread_report(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    legacy = tmp_path / "spy_iron_fly" / "daily_backtest.csv"
    legacy.parent.mkdir()
    legacy.write_text("old one-cent spread history")
    session = {"date": "2024-02-01", "open": "09:30", "close": "16:00"}
    monkeypatch.setattr(job, "price_session", lambda *_: (None, "no_option_entry"))
    with httpx.Client(base_url="https://calendar.test",
                      transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[session]))) as client:
        job.refresh(date(2024, 2, 1), client, None)
    saved = report.read_period()
    assert saved["end"] == session["date"] and saved["missing_dates"] == [session["date"]]
    assert saved["summary"]["trades"] == 0 and saved["summary"]["win_rate_pct"] is None
    assert saved["performance"] == {"initial_equity": 5000, "ending_equity": 5000,
                                    "total_return_pct": 0, "max_drawdown_pct": 0, "ytd_year": 2024, "ytd_pnl": 0}
    assert legacy.read_text() == "old one-cent spread history"


def test_seeded_spy_refresh_prices_only_new_sessions(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    header = ",".join(report.LEGACY_FIELDS) + "\n"
    spy_bundle.write_text(header + "2024-02-01,1,10,1.5,0,5.00,0,0.18,4.82\n")
    original = spy_bundle.read_bytes()
    priced = []

    def calendar(request):
        assert request.url.params["start"] == request.url.params["end"] == "2024-02-02"
        return httpx.Response(200, json=[{"date": "2024-02-02", "open": "09:30", "close": "16:00"}])

    def price(_, session):
        priced.append(session["date"])
        return {"gross_pnl_usd": "1", "fees_usd": "0.18", "commissions_usd": "0", "net_pnl_usd": "0.82"}, None

    monkeypatch.setattr(job, "price_session", price)
    with httpx.Client(base_url="https://calendar.test", transport=httpx.MockTransport(calendar)) as client:
        job.refresh(date(2024, 2, 2), client, None)
        job.refresh(date(2024, 2, 2), client, None)
    assert priced == ["2024-02-02"] and spy_bundle.read_bytes() == original
    assert report.period_csv() == report.daily_csv_path()
    assert report.read_period()["costs"]["net_pnl"] == 5.64
