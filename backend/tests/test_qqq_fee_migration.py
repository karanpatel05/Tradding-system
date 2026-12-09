"""The one-time FINRA TAF re-pricing of stored QQQ backtest rows (real fees, ADR-0012):
exact (+$0.01 per traded 1-lot day), once per CSV, before the bundled snapshot seeds a
published CSV (which would otherwise count the TAF twice). XSP/SPY rows untouched."""
import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.config import get_settings
from app.services import qqq_backtest_report as report
from app.services.alpaca_option_costs import option_costs
from scripts import qqq_fee_migration as mig
from scripts import refresh_qqq_backtest as job

BUNDLED = Path(report.__file__).resolve().parents[1] / "data" / "backtests" / "qqq_credit_spread"


def _write(path, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=report.DAILY_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(dict.fromkeys(report.DAILY_FIELDS, "") | r)


def _traded(d, fees="0.18", gross="15.00"):
    net = Decimal(gross) - Decimal(fees)
    return {"date": d, "status": "traded", "side": "put", "short_strike": "420", "long_strike": "419",
            "entry_credit": "0.41", "exit_debit": "0.26", "exit_method": "bar", "gross_pnl_usd": gross,
            "commissions_usd": "0.00", "fees_usd": fees, "net_pnl_usd": f"{net:.2f}", "reason": ""}


def test_the_delta_is_what_option_costs_adds_for_any_proceeds():
    assert mig.taf_delta() == Decimal("0.01")
    for proceeds in (0, 120, 343, 10_000):
        a = option_costs(buys=2, sells=2, sell_premium_usd=proceeds, finra_taf=True)[1]
        b = option_costs(buys=2, sells=2, sell_premium_usd=proceeds)[1]
        assert a - b == mig.taf_delta()


def test_migrates_traded_rows_once(tmp_path):
    path = tmp_path / "daily.csv"
    skipped = {"date": "2024-02-02", "status": "missing", "side": "put", "short_strike": "425",
               "long_strike": "424", "reason": "missing_paired_entry"}
    _write(path, [_traded("2024-02-01"), skipped])
    assert mig.migrate(path) == 1
    rows = {r["date"]: r for r in csv.DictReader(path.open())}
    assert rows["2024-02-01"]["fees_usd"] == "0.19" and rows["2024-02-01"]["net_pnl_usd"] == "14.81"
    assert rows["2024-02-02"]["fees_usd"] == ""
    assert mig.migrate(path) is None                                   # never twice
    assert next(csv.DictReader(path.open()))["fees_usd"] == "0.19"


def test_the_refresh_migrates_the_published_csv_before_seeding(tmp_path, monkeypatch):
    """Published rows (old basis) get the TAF; bundled rows seeded afterwards already
    carry it and are not re-priced."""
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    bundle = tmp_path / "bundle" / "daily.csv"
    bundle.parent.mkdir()
    _write(bundle, [_traded("2024-02-01", fees="0.19"), _traded("2024-02-05", fees="0.19")])
    monkeypatch.setattr(report, "bundled_csv_path", lambda: bundle)
    published = report.daily_csv_path()
    published.parent.mkdir(parents=True, exist_ok=True)
    _write(published, [_traded("2024-02-01", fees="0.18")])            # priced before the TAF
    monkeypatch.setattr(job, "exchange_sessions", lambda *a: [])
    job.refresh(date(2024, 2, 5), None, None)
    rows = {r["date"]: r for r in csv.DictReader(published.open())}
    assert rows["2024-02-01"]["fees_usd"] == "0.19"
    assert rows["2024-02-05"]["fees_usd"] == "0.19"                    # seeded, not +0.01 again
    job.refresh(date(2024, 2, 5), None, None)
    assert {r["date"]: r["fees_usd"] for r in csv.DictReader(published.open())} == \
        {"2024-02-01": "0.19", "2024-02-05": "0.19"}


def test_the_bundled_snapshot_is_migrated_and_marked():
    assert (BUNDLED / mig.MARKER).is_file()
    rows = list(csv.DictReader((BUNDLED / "daily_alpaca_zero_spread.csv").open()))
    first = next(r for r in rows if r["date"] == "2024-02-01")
    assert first["fees_usd"] == "0.19" and first["net_pnl_usd"] == "14.81"
