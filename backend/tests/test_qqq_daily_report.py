from datetime import date

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import get_settings
from app.main import app
from app.services import qqq_backtest_report as report
from scripts import refresh_qqq_backtest as job
from scripts.daily_backtest import publish_rows


def row(day, status="traded", **kwargs):
    result = dict.fromkeys(report.DAILY_FIELDS, "")
    if status in ("traded", "unresolved"):
        result.update(side="put", short_strike="400", long_strike="399", entry_credit="0.50")
    if status == "traded":
        result.update(exit_method="bar", exit_debit="0.60", gross_pnl_usd="-10.00",
                      commissions_usd="0", fees_usd="0.10", net_pnl_usd="-10.10")
    else:
        result["reason"] = status
    return dict(result, date=day, status=status) | kwargs


def both(r):
    """One replay prices both series; the hold row settles at expiry instead of 15:50."""
    return {"close": r, "hold": dict(r, exit_method="expiry") if r["exit_method"] else r}


@pytest.fixture(autouse=True)
def no_bundled_hold(tmp_path, monkeypatch):
    monkeypatch.setattr(report.hold, "bundled_csv_path", lambda: tmp_path / "no-bundled-hold.csv")


def test_daily_api_summary_coverage_and_download(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    monkeypatch.setattr(report, "bundled_csv_path", lambda: tmp_path / "no-bundled-qqq.csv")
    api = TestClient(app)
    reports = f"/api/strategies/{report.KEY}/backtest/reports"
    assert api.get(reports).json() == {"reports": [], "can_run": False}
    rows = [row("2024-02-01"), row("2024-02-02", exit_debit="0", gross_pnl_usd="50", net_pnl_usd="49.90", exit_method="intrinsic"),
            row("2024-02-05", "unresolved"), row("2024-02-06", "skipped"), row("2024-02-07", "missing")]
    path = report.daily_csv_path()
    path.parent.mkdir()
    publish_rows(path, {r["date"]: r for r in rows}, report)
    assert [r["id"] for r in api.get(reports).json()["reports"]] == [report.REPORT_ID]
    detail = api.get(f"{reports}/{report.REPORT_ID}").json()
    assert detail["summary"] == {"trades": 2, "wins": 1, "win_rate_pct": 50,
                                 "total_pnl": 39.8, "max_drawdown": -10.1}
    assert detail["costs"] == {"gross_pnl": 40, "commissions": 0, "fees": 0.2, "net_pnl": 39.8}
    assert detail["cost_model"]
    assert detail["performance"] == {"initial_equity": 1000, "ending_equity": None,
                                     "total_return_pct": None, "max_drawdown_pct": None, "ytd_year": 2024, "ytd_pnl": None}
    assert [r["pnl"] for r in detail["sessions"]] == [-10.1, 49.9]
    assert detail["intrinsic_exits"] == 1
    for field, day in [("unresolved_dates", "05"), ("skipped_dates", "06"), ("missing_dates", "07")]:
        assert detail[field] == [f"2024-02-{day}"]
    download = detail["downloads"][0]["url"]
    assert api.get(download).content == path.read_bytes()
    assert api.get(download.replace(report.KEY, "spy_iron_fly")).status_code == 404
    assert api.get(download.replace(report.FILENAME, "private.csv")).status_code == 404
    original = path.read_bytes()
    with pytest.raises(ValueError):
        publish_rows(path, {"one": row("2024-02-01", net_pnl_usd="-999.00")}, report)
    assert path.read_bytes() == original
    path.write_text("corrupt CSV")
    assert api.get(download).status_code == 404


def test_catchup_retries_and_preserves_entered_trades(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    monkeypatch.setattr(report, "bundled_csv_path", lambda: tmp_path / "no-bundled-qqq.csv")
    friday = {"date": "2026-11-27", "open": "09:30", "close": "13:00"}
    monday = {"date": "2026-11-30", "open": "09:30", "close": "16:00"}

    def calendar(req):
        assert req.method == "GET" and req.url.path == "/v2/calendar"
        end = req.url.params["end"]
        return httpx.Response(200, json=[s for s in (friday, monday) if s["date"] <= end])

    prices = iter(["unresolved", "missing", "traded", "offline", "skipped"])
    calls = []

    def price(_client, s):
        calls.append(s)
        status = next(prices)
        if status == "offline":
            raise ConnectionError("offline")
        return both(row(s["date"], status))

    monkeypatch.setattr(job, "price_session", price)
    with httpx.Client(base_url="https://test", transport=httpx.MockTransport(calendar)) as client:
        for day in (26, 27, 28):
            job.refresh(date(2026, 11, day), client, None)
        assert report.read()["unresolved_dates"] == [friday["date"]]
        job.refresh(date(2026, 11, 29), client, None)
        original = report.daily_csv_path().read_bytes()
        with pytest.raises(ConnectionError):
            job.refresh(date(2026, 11, 30), client, None)
        assert report.daily_csv_path().read_bytes() == original
        job.refresh(date(2026, 11, 30), client, None)
        job.refresh(date(2026, 11, 30), client, None)
        assert calls == [friday, friday, friday, monday, monday]
        assert report.read()["skipped_dates"] == [monday["date"]]
        assert report.read()["performance"] == {"initial_equity": 1000, "ending_equity": 989.9,
                                                "total_return_pct": -1.01, "max_drawdown_pct": -1.01, "ytd_year": 2026, "ytd_pnl": -10.1}


def test_prior_year_unresolved_exit_still_allows_ytd(tmp_path):
    path = tmp_path / "daily.csv"
    rows = [row("2024-12-30"), row("2024-12-31", "unresolved"), row("2025-01-02")]
    publish_rows(path, {r["date"]: r for r in rows}, report)
    perf = report.load_daily_csv(path)["performance"]
    assert (perf["ytd_year"], perf["ytd_pnl"], perf["ending_equity"]) == (2025, -10.1, None)


def test_bundled_report_downloads_before_refresh_and_extends_into_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "writable-cache"))
    bundle = tmp_path / "bundled.csv"
    monkeypatch.setattr(report, "bundled_csv_path", lambda: bundle)
    friday = "2024-02-02"
    monday = "2024-02-05"
    publish_rows(bundle, {day: row(day) for day in ("2024-02-01", friday)}, report)
    hold_bundle = tmp_path / "bundled-hold.csv"
    monkeypatch.setattr(report.hold, "bundled_csv_path", lambda: hold_bundle)
    publish_rows(hold_bundle, {day: both(row(day))["hold"] for day in ("2024-02-01", friday)}, report.hold)
    snapshot = bundle.read_bytes()
    client = TestClient(app)
    root = f"/api/strategies/{report.KEY}/backtest/reports"
    catalog = client.get(root).json()["reports"]
    assert [(r["id"], r["end"]) for r in catalog] == [(report.HOLD_REPORT_ID, friday), (report.REPORT_ID, friday)]
    detail = client.get(f"{root}/{report.REPORT_ID}").json()
    url = detail["downloads"][0]["url"]
    assert client.get(url).content == snapshot
    runtime = report.daily_csv_path()
    assert not runtime.exists()

    def calendar(request):
        days = ["2024-02-01", friday, monday]
        bounds = request.url.params
        return httpx.Response(200, json=[{"date": day, "open": "09:30", "close": "16:00"}
                                         for day in days if bounds["start"] <= day <= bounds["end"]])

    priced = []
    def price(_client, session):
        priced.append(session["date"])
        return both(row(session["date"]))

    monkeypatch.setattr(job, "price_session", price)
    with httpx.Client(base_url="https://test", transport=httpx.MockTransport(calendar)) as market:
        job.refresh(date.fromisoformat(monday), market, None)
        job.refresh(date.fromisoformat(monday), market, None)
    detail = client.get(f"{root}/{report.REPORT_ID}").json()
    assert (detail["end"], detail["summary"]["trades"]) == (monday, 3)
    assert client.get(url).content == runtime.read_bytes()
    assert priced == [monday] and bundle.read_bytes() == snapshot
    assert report.hold.read()["end"] == monday and report.hold.daily_csv_path().exists()


@pytest.mark.parametrize("invalid", [
    {"fees_usd": "-0.10", "net_pnl_usd": "-9.90"},
    {"commissions_usd": "NaN"},
    {"gross_pnl_usd": "-10.01", "net_pnl_usd": "-10.11"},
    {"status": "missing", "reason": "missing_paired_entry"},
])
def test_invalid_costs_rejected_before_publication(tmp_path, invalid):
    path = tmp_path / "daily.csv"
    with pytest.raises(ValueError):
        publish_rows(path, {"one": row("2024-02-01") | invalid}, report)
    assert not path.exists()


def test_refresh_is_complete_only_when_both_series_are(tmp_path, monkeypatch):
    """The nightly job retries until refresh() is complete; a hold row still waiting for
    its expiry close keeps it incomplete even when the 15:50 row traded."""
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    monkeypatch.setattr(report, "bundled_csv_path", lambda: tmp_path / "no-bundled-qqq.csv")
    monday = {"date": "2026-11-30", "open": "09:30", "close": "16:00"}
    hold_status = iter(["unresolved", "traded"])

    def price(_client, s):
        close = row(s["date"])
        status = next(hold_status)
        hold = both(close)["hold"] if status == "traded" else row(s["date"], "unresolved",
                                                                  reason="missing_expiry_close")
        return {"close": close, "hold": hold}

    monkeypatch.setattr(job, "price_session", price)
    calendar = httpx.MockTransport(lambda req: httpx.Response(200, json=[monday]))
    with httpx.Client(base_url="https://test", transport=calendar) as client:
        assert job.refresh(date(2026, 11, 30), client, None) is False
        assert report.read()["end"] == monday["date"]
        assert report.hold.read()["unresolved_dates"] == [monday["date"]]
        assert job.refresh(date(2026, 11, 30), client, None) is True
        assert report.hold.read()["unresolved_dates"] == []
