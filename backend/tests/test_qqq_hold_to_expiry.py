"""QQQ backtest, hold to expiry (ADR-0022 section 7): settlement at the session close,
pin-day flag, entry-only fees, and the 15:50-close series kept for comparison."""
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.main import app
from app.services import qqq_backtest_report as report
from app.services.alpaca_option_costs import option_costs
from scripts.daily_backtest import publish_rows
from scripts.qqq_backtest_days import FIELDS, price_bars
from tests.test_qqq_backtest_days import DAY, EARLY, bar, options, stocks

# The fixture's entry: short 1.43, long 1.01 -> 0.42 credit. Puts are 500/499, calls 500/501.
CREDIT = Decimal("0.42")
COMMISSION, FEES = option_costs(buys=1, sells=1, sell_premium_usd=Decimal("143.00"), finra_taf=True)


def settle(spot, *, call=False, session=DAY, clock=None):
    equity = stocks(session, first=500.45, last=499.42) if call else stocks(session)
    clock = clock or ("12:59" if session == EARLY else "15:59")   # completes at the close
    equity.append(bar(session, clock, spot))
    return price_bars(session, equity, options(session, call=call), "hold")


@pytest.mark.parametrize("call, spot, debit, method", [
    # puts 500/499
    (False, 501, "0.00", "expiry"),        # both OTM: keep the credit
    (False, 500, "0.00", "expiry"),        # exactly at the short strike: not assigned
    (False, 499.40, "0.60", "expiry_pin"),  # between: short assigned, long expires
    (False, 499, "1.00", "expiry_pin"),    # at the long strike: long not exercised
    (False, 498, "1.00", "expiry"),        # both ITM: max loss
    # calls 500/501
    (True, 499, "0.00", "expiry"),
    (True, 500, "0.00", "expiry"),          # exactly at the short strike: not assigned
    (True, 500.30, "0.30", "expiry_pin"),
    (True, 501, "1.00", "expiry_pin"),
    (True, 502.50, "1.00", "expiry"),
])
def test_settlement_cases(call, spot, debit, method):
    row = settle(spot, call=call)
    gross = (CREDIT - Decimal(debit)) * 100
    assert tuple(row) == FIELDS
    assert row["side"] == ("call" if call else "put")
    assert (row["status"], row["entry_credit"], row["exit_debit"], row["exit_method"]) == (
        "traded", "0.42", debit, method)
    assert row["gross_pnl_usd"] == f"{gross:.2f}"
    assert (row["commissions_usd"], row["fees_usd"]) == (f"{COMMISSION:.2f}", f"{FEES:.2f}")
    assert row["net_pnl_usd"] == f"{gross - COMMISSION - FEES:.2f}"


def test_max_loss_is_width_minus_credit_minus_fees():
    row = settle(490)
    assert Decimal(row["net_pnl_usd"]) == (CREDIT - 1) * 100 - COMMISSION - FEES


def test_half_day_settles_at_1300():
    assert settle(499.40, session=EARLY)["exit_method"] == "expiry_pin"
    # A late print after the 13:00 close is not the settlement price.
    equity = stocks(EARLY)
    equity += [bar(EARLY, "12:59", 501), bar(EARLY, "13:00", 400)]
    assert price_bars(EARLY, equity, options(EARLY), "hold")["exit_debit"] == "0.00"


def test_latest_close_in_window_or_unresolved():
    assert settle(498, clock="15:44")["exit_debit"] == "1.00"    # completes 15:45, still in window
    row = settle(498, clock="15:43")
    assert (row["status"], row["reason"], row["entry_credit"], row["net_pnl_usd"]) == (
        "unresolved", "missing_expiry_close", "0.42", "")
    equity = stocks() + [bar(DAY, "15:50", 498), bar(DAY, "15:59", 501)]
    assert price_bars(DAY, equity, options(), "hold")["exit_debit"] == "0.00"


def test_entry_identical_and_close_series_unchanged():
    equity = stocks() + [bar(DAY, "15:59", 498)]
    legs = options()
    hold, close = price_bars(DAY, equity, legs, "hold"), price_bars(DAY, equity, legs)
    shared = ("date", "side", "short_strike", "long_strike", "entry_credit")
    assert {k: hold[k] for k in shared} == {k: close[k] for k in shared}
    # The 15:50 series still exits on the 15:48–15:50 bars with four fills.
    assert (close["exit_method"], close["exit_debit"], close["gross_pnl_usd"]) == ("bar", "0.25", "17.00")
    assert (hold["exit_method"], hold["exit_debit"], hold["gross_pnl_usd"]) == ("expiry", "1.00", "-58.00")
    # A skip is the same row in both series.
    flat = stocks(first=500.45)
    assert price_bars(DAY, flat, {}, "hold") == price_bars(DAY, flat, {}) != {}


def hold_row(day, method="expiry", debit="0.00", status="traded"):
    row = dict.fromkeys(report.DAILY_FIELDS, "") | {"date": day, "status": status}
    if status != "traded":
        return row | {"reason": status}
    gross = (Decimal("0.50") - Decimal(debit)) * 100
    return row | {"side": "put", "short_strike": "400", "long_strike": "399", "entry_credit": "0.50",
                  "exit_debit": debit, "exit_method": method, "gross_pnl_usd": f"{gross:.2f}",
                  "commissions_usd": "0.00", "fees_usd": "0.10", "net_pnl_usd": f"{gross - Decimal('0.10'):.2f}"}


def test_each_series_accepts_only_its_own_exit_methods(tmp_path):
    with pytest.raises(ValueError):
        publish_rows(tmp_path / "hold.csv", {"d": hold_row("2024-02-01", "bar")}, report.hold)
    with pytest.raises(ValueError):
        publish_rows(tmp_path / "close.csv", {"d": hold_row("2024-02-01", "expiry")}, report)
    with pytest.raises(ValueError):   # P&L must match credit - debit
        publish_rows(tmp_path / "hold.csv", {"d": hold_row("2024-02-01") | {"exit_debit": "0.10"}}, report.hold)


def test_api_lists_hold_first_with_pin_days(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path))
    monkeypatch.setattr(report, "bundled_csv_path", lambda: tmp_path / "none.csv")
    monkeypatch.setattr(report.hold, "bundled_csv_path", lambda: tmp_path / "none-hold.csv")
    rows = [hold_row("2024-02-01"), hold_row("2024-02-02", "expiry_pin", "0.70"),
            hold_row("2024-02-05", "expiry", "1.00"), hold_row("2024-02-06", status="skipped")]
    path = report.hold.daily_csv_path()
    path.parent.mkdir()
    publish_rows(path, {r["date"]: r for r in rows}, report.hold)
    close = [dict(r, exit_method="bar") if r["status"] == "traded" else r for r in rows]
    publish_rows(report.daily_csv_path(), {r["date"]: r for r in close}, report)

    api = TestClient(app)
    root = f"/api/strategies/{report.KEY}/backtest/reports"
    assert [r["id"] for r in api.get(root).json()["reports"]] == [report.HOLD_REPORT_ID, report.REPORT_ID]
    detail = api.get(f"{root}/{report.HOLD_REPORT_ID}").json()
    assert detail["summary"] == {"trades": 3, "wins": 1, "win_rate_pct": 33.33,
                                 "total_pnl": -20.3, "max_drawdown": -70.2, "pin_days": 1}
    assert detail["pin_dates"] == ["2024-02-02"]
    assert "hold to expiry" in detail["label"]
    old = api.get(f"{root}/{report.REPORT_ID}").json()
    assert "pin_days" not in old["summary"] and old["intrinsic_exits"] == 0
    download = detail["downloads"][0]["url"]
    assert download.endswith(f"/{report.HOLD_REPORT_ID}/files/{report.HOLD_FILENAME}")
    assert api.get(download).content == path.read_bytes()
    assert api.get(download.replace(report.HOLD_FILENAME, report.FILENAME)).status_code == 404
    trades = api.get(f"{root}/{report.HOLD_REPORT_ID}/trades").json()["trades"]
    assert trades["2024-02-02"]["exit_method"] == "expiry_pin"


def test_snapshot_builder_replays_spread_days_and_copies_the_rest(tmp_path, monkeypatch):
    import httpx
    from scripts import build_qqq_hold_snapshot as builder

    monkeypatch.setattr(builder, "PAUSE_SECONDS", 0)
    equity = stocks() + [bar(DAY, "15:59", 499.40)]
    legs = options()
    traded = price_bars(DAY, equity, legs)
    skipped = dict(traded, date="2026-11-24", status="skipped", side="", short_strike="", long_strike="",
                   entry_credit="", exit_debit="", exit_method="", gross_pnl_usd="", commissions_usd="",
                   fees_usd="", net_pnl_usd="", reason="flat_first_hour")
    stale = dict(traded, exit_debit="0.26", gross_pnl_usd="16.00",
                 net_pnl_usd=f"{Decimal(traded['net_pnl_usd']) - 1:.2f}")
    base = tmp_path / "base.csv"
    publish_rows(base, {"a": skipped, "b": stale}, report)

    def calendar(request):
        return httpx.Response(200, json=[{"date": "2026-11-24", "open": "09:30", "close": "16:00"},
                                         {"date": DAY["date"], "open": "09:30", "close": "16:00"}])

    def data(request):
        if request.url.path == "/v2/stocks/bars":
            return httpx.Response(200, json={"bars": {"QQQ": equity}})
        return httpx.Response(200, json={"bars": legs})

    out = tmp_path / "hold.csv"
    with httpx.Client(base_url="https://c", transport=httpx.MockTransport(calendar)) as cal, \
         httpx.Client(base_url="https://d", transport=httpx.MockTransport(data)) as market:
        assert builder.build(base, out, cal, market) == [DAY["date"]]
    built = report.hold.load_daily_csv(out)
    assert built["skipped_dates"] == ["2026-11-24"] and built["pin_dates"] == [DAY["date"]]
