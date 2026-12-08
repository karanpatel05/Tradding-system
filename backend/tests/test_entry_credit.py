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
