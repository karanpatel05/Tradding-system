"""session.entry_credit on /api/strategies: the strategy's own entry (net credit per
unit as filled x units entered x multiplier), or null. Never derived from P&L."""
import pytest

from app.strategies.registry import list_strategies
from tests.test_strategies_architecture import client  # noqa: F401

QQQ, XSP = "qqq_credit_spread", "xsp_iron_fly"


def _strat(key):
    return next(s for s in list_strategies() if s.key == key)


def _row(client, key):
    return next(s for s in client.get("/api/strategies").json()["strategies"] if s["key"] == key)


def _hook(monkeypatch, key, value=None, exc=None):
    async def entry_credit(today):
        if exc:
            raise exc
        return value
    monkeypatch.setattr(_strat(key), "entry_credit", entry_credit)


def test_entry_credit_totals_the_strategys_entry(client, monkeypatch):
    _hook(monkeypatch, XSP, {"per_unit": 4.05, "quantity": 10, "multiplier": 100})
    _hook(monkeypatch, QQQ, {"per_unit": 0.3998, "quantity": 51})
    assert _row(client, XSP)["session"]["entry_credit"] == {
        "per_unit": 4.05, "quantity": 10, "multiplier": 100, "total": 4050.0}
    assert _row(client, QQQ)["session"]["entry_credit"] == {
        "per_unit": 0.3998, "quantity": 51, "multiplier": 100, "total": 2038.98}


def test_no_entry_today_is_null(client):
    # the base default (no override yet) and a strategy without an entry both give null
    for row in client.get("/api/strategies").json()["strategies"]:
        assert row["session"]["entry_credit"] is None


@pytest.mark.parametrize("value", [{"per_unit": None, "quantity": 10},
                                   {"per_unit": 4.05}, {"per_unit": 0, "quantity": 10},
                                   {"per_unit": 4.05, "quantity": 0},
                                   {"per_unit": float("nan"), "quantity": 1},
                                   {"per_unit": "x", "quantity": 1}])
def test_a_malformed_entry_is_null(client, monkeypatch, value):
    _hook(monkeypatch, XSP, value)
    assert _row(client, XSP)["session"]["entry_credit"] is None


def test_a_failing_hook_never_blanks_the_list(client, monkeypatch):
    _hook(monkeypatch, XSP, exc=RuntimeError("store down"))
    _hook(monkeypatch, QQQ, {"per_unit": 0.40, "quantity": 2})
    assert _row(client, XSP)["session"]["entry_credit"] is None
    assert _row(client, QQQ)["session"]["entry_credit"]["total"] == 80.0


def test_coming_soon_strategies_never_call_the_hook(client, monkeypatch):
    soon = [s for s in list_strategies() if not s.ready]
    for s in soon:
        _hook(monkeypatch, s.key, exc=AssertionError("must not be called"))
    for row in client.get("/api/strategies").json()["strategies"]:
        if row["key"] in {s.key for s in soon}:
            assert row["session"]["entry_credit"] is None


# --- the real XSP and QQQ hooks, from their own session stores ----------------------
from datetime import datetime, time, timezone  # noqa: E402

from app.strategies.iron_fly import store as fly_store  # noqa: E402
from app.strategies.qqq_credit_spread import store as spread_store  # noqa: E402
from tests.test_strategies_architecture import DAY  # noqa: E402


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def test_xsp_entry_credit_is_the_filled_combo(client):
    _run(fly_store.create_session(XSP, DAY, status="open", ticker="XSP", mode="alpaca_paper",
                                  contracts=10, net_credit=4.05, mid_credit=4.20,
                                  entry_time=datetime.combine(DAY, time(14, 45), timezone.utc)))
    assert _row(client, XSP)["session"]["entry_credit"] == {
        "per_unit": 4.05, "quantity": 10, "multiplier": 100, "total": 4050.0}


def test_xsp_before_the_fill_has_no_entry_credit(client):
    # "entering": a planned credit exists, but nothing has filled (no entry_time)
    _run(fly_store.create_session(XSP, DAY, status="entering", ticker="XSP", mode="alpaca_paper",
                                  contracts=10, net_credit=4.20, mid_credit=4.20))
    assert _row(client, XSP)["session"]["entry_credit"] is None


def test_qqq_entry_credit_is_the_fill_after_reprices_and_survives_the_close(client):
    _run(spread_store.create_session(QQQ, DAY, status="closed", data={
        "limit_credit": 0.42, "filled_credit": 0.39, "entry_quantity": 51, "open_qty": 0,
        "entry_order": {"status": "filled", "fill_price": 0.39, "last_limit": 0.38}}))
    assert _row(client, QQQ)["session"]["entry_credit"] == {
        "per_unit": 0.39, "quantity": 51, "multiplier": 100, "total": 1989.0}


def test_qqq_never_reports_the_limit_when_no_fill_price_was_recorded(client):
    # the runner falls back to the limit for filled_credit when the fill had no price
    _run(spread_store.create_session(QQQ, DAY, status="open", data={
        "limit_credit": 0.42, "filled_credit": 0.42, "entry_quantity": 5, "open_qty": 5,
        "entry_order": {"status": "filled", "fill_price": None}}))
    assert _row(client, QQQ)["session"]["entry_credit"] is None


def test_qqq_skipped_day_has_no_entry_credit(client):
    _run(spread_store.create_session(QQQ, DAY, status="skipped", data={"signal": None}))
    assert _row(client, QQQ)["session"]["entry_credit"] is None
