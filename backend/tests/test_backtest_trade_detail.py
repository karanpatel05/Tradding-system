"""Per-day trade detail behind the SPY and QQQ daily backtests: SPY leg columns
(strikes, entry/exit prices) must reproduce each day's gross P&L, older exports
without them keep working, and GET .../backtest/reports/{id}/trades serves them.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_detail.db ../.venv/bin/python -m pytest tests/test_backtest_trade_detail.py
"""
import csv
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.services import qqq_backtest_report as qqq
from app.services import spy_research_report as research
from scripts import refresh_spy_backtest as job
from scripts.spy_research_days import fly_detail, price_fly

# One priced day: body 500, call stopped at 1.70, put and wings expire at a 505 close.
SHORTS, WINGS, STOPS = {"C": 1.0, "P": 1.5}, {"C": 0.2, "P": 0.1}, {"C": 1.7, "P": None}
COSTS = price_fly(500, 505, SHORTS, WINGS, STOPS)
DETAIL = fly_detail(500, 499.5, 505, SHORTS, WINGS, STOPS, {"C": "market", "P": "model"})


def _row(day, **over):
    row = {"date": day, "contracts": "1", "wing_width": "10", "stop_multiple": "1.5",
           "full_bid_ask_spread": "0", **COSTS, **DETAIL}
    return row | over


def _write(path, rows, fields=research.DAILY_FIELDS):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def test_leg_detail_reproduces_gross_pnl():
    legs = research.fly_legs(_row("2024-02-01"))
    assert [(l["role"], l["strike"], l["entry"], l["exit"], l["exit_method"]) for l in legs] == [
        ("short_call", 500.0, 1.0, 1.7, "stop"), ("long_call", 510.0, 0.2, 0.0, "expiry"),
        ("short_put", 500.0, 1.5, 0.0, "expiry"), ("long_put", 490.0, 0.1, 0.0, "expiry")]
    assert legs[3]["entry_source"] == "model"
    gross = 100 * sum((1 if l["action"] == "sell" else -1) * (l["entry"] - l["exit"]) for l in legs)
    assert round(gross, 6) == float(COSTS["gross_pnl_usd"]) == 50.0


@pytest.mark.parametrize("over, match", [
    ({"short_put_exit": "0.0100"}, "reproduce gross"),
    ({"long_call_exit": ""}, "Partial"),
    ({"call_wing_strike": "505"}, "Inconsistent"),
    ({"short_call_exit_method": "target"}, "Inconsistent"),
])
def test_bad_leg_detail_is_rejected(over, match):
    with pytest.raises(ValueError, match=match):
        research.fly_legs(_row("2024-02-01", **over))


def test_new_export_parses_and_a_gap_cannot_carry_legs(tmp_path):
    path = tmp_path / "daily.csv"
    gap = {"date": "2024-02-02", "contracts": "0", "wing_width": "10", "stop_multiple": "1.5",
           "full_bid_ask_spread": "0"}
    _write(path, [_row("2024-02-01"), gap])
    period = research.load_daily_csv(path)
    assert period["sessions"] == [{"date": "2024-02-01", "pnl": float(COSTS["net_pnl_usd"])}]
    assert "2024-02-02" in period["missing_dates"]
    _write(path, [_row("2024-02-01"), gap | {"body_strike": "500"}])
    with pytest.raises(ValueError, match="gap"):
        research.load_daily_csv(path)


def test_trades_borrow_detail_from_the_other_export_only_for_the_same_pnl(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    _write(spy_bundle, [_row("2024-02-01"), _row("2024-02-05")])
    # The runtime export ends later and wins, but predates the leg columns.
    legacy = [_row("2024-02-01"), _row("2024-02-05", net_pnl_usd="1.000000", fees_usd="49.00"),
              _row("2024-02-06")]
    _write(research.daily_csv_path(), legacy, fields=research.LEGACY_FIELDS)
    assert research.period_csv() == research.daily_csv_path()
    trades = research.trades()
    assert trades["2024-02-01"]["legs"][0]["strike"] == 500.0          # borrowed, same P&L
    assert trades["2024-02-01"]["spot_entry"] == 499.5
    assert trades["2024-02-05"]["legs"] is None                         # different P&L: not borrowed
    assert trades["2024-02-06"]["legs"] is None                         # not in the bundle
    assert trades["2024-02-06"]["net_pnl"] == float(COSTS["net_pnl_usd"])


def test_refresh_fills_missing_detail_without_touching_published_pnl(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    _write(spy_bundle, [_row("2024-02-01")])
    runtime = research.daily_csv_path()
    _write(runtime, [_row("2024-02-01")], fields=research.LEGACY_FIELDS)
    before = {k: v for k, v in next(csv.DictReader(runtime.open())).items()}

    def calendar(request):
        return httpx.Response(200, json=[{"date": "2024-02-02", "open": "09:30", "close": "16:00"}])

    monkeypatch.setattr(job, "price_session", lambda *_: ({**COSTS, **DETAIL}, None))
    with httpx.Client(base_url="https://calendar.test", transport=httpx.MockTransport(calendar)) as client:
        job.refresh(date(2024, 2, 2), client, None)
    rows = list(csv.DictReader(runtime.open()))
    assert tuple(rows[0].keys()) == research.DAILY_FIELDS
    assert {k: rows[0][k] for k in research.LEGACY_FIELDS} == before   # published figures unchanged
    assert rows[0]["body_strike"] == "500" and rows[1]["short_call_exit_method"] == "stop"


def test_trades_route_serves_spy_legs_and_qqq_strikes(tmp_path, monkeypatch, spy_bundle):
    monkeypatch.setattr(get_settings(), "history_cache_dir", str(tmp_path / "cache"))
    _write(spy_bundle, [_row("2024-02-01")])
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
    spy = client.get(base.format(research.KEY, research.PERIOD_ID)).json()["trades"]
    assert spy["2024-02-01"]["legs"][1] == {"role": "long_call", "action": "buy", "right": "C", "strike": 510.0,
                                             "entry": 0.2, "exit": 0.0, "exit_method": "expiry",
                                             "entry_source": "market"}
    q = client.get(base.format(qqq.KEY, qqq.REPORT_ID)).json()["trades"]
    assert q["2024-02-01"] == {"status": "traded", "side": "put", "short_strike": 420.0, "long_strike": 419.0,
                               "entry_credit": 0.41, "exit_debit": 0.26, "exit_method": "bar",
                               "gross_pnl": 15.0, "commissions": 0.0, "fees": 0.18, "net_pnl": 14.82,
                               "reason": None}
    assert q["2024-02-02"]["status"] == "missing" and q["2024-02-02"]["reason"] == "missing_paired_entry"
    assert client.get(base.format(research.KEY, research.REPORT_ID)).status_code == 404
    assert client.get(base.format("nope", "x")).status_code == 404


def test_qqq_sessions_view_reports_its_fixed_sizing(monkeypatch):
    """The Strategies page shows QQQ's per-spread capital and contract cap instead
    of an allocation input, because max_contracts pins every trade to one spread."""
    import asyncio

    from app.strategies.qqq_credit_spread import store
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

    async def no_sessions(key, limit=10):
        return []

    monkeypatch.setattr(store, "recent_sessions", no_sessions)
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(max_contracts=1, capital_per_spread=1000.0,
                                                           first_spread_capital=500.0))
    monkeypatch.setattr(strat, "daemon_status", lambda: {"running": False})
    view = asyncio.run(strat.status_view())
    assert view["sizing"] == {"capital_per_spread": 1000.0, "first_spread_capital": 500.0, "max_contracts": 1}
