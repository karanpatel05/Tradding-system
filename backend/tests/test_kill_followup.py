"""K1: the kill switch's post-flatten reconcile (each strategy's after_kill_reconcile)."""
from __future__ import annotations

import asyncio

import pytest

from app.engine import kill_followup as kf


class Hook:
    def __init__(self, key, results=None, exc=None, delay=0.0):
        self.key = key
        self.results = list(results or [[]])
        self.exc = exc
        self.delay = delay
        self.calls = 0

    async def after_kill_reconcile(self):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.results[min(self.calls - 1, len(self.results) - 1)]


@pytest.fixture
def sent(monkeypatch):
    out = {"alerts": [], "journal": []}

    async def alert(kind, message, data=None):
        out["alerts"].append((kind, message, data))

    async def journal(message, **kw):
        out["journal"].append((message, kw))
    from app.services import alerts, journal as journal_mod
    monkeypatch.setattr(alerts, "send_alert", alert)
    monkeypatch.setattr(journal_mod, "log_event", journal)
    return out


def hooks(monkeypatch, *hs):
    monkeypatch.setattr(kf, "_hooks", lambda: list(hs))


def test_clean_reconcile_reports_nothing(monkeypatch, sent):
    h = Hook("qqq_credit_spread")
    hooks(monkeypatch, h)
    assert asyncio.run(kf.first_pass(second_pass=False)) == []
    assert h.calls == 1 and sent["alerts"] == [] and sent["journal"] == []


def test_first_pass_problems_are_reported_not_alerted(monkeypatch, sent):
    """The flatten's own close may still be filling: no alert on the first pass."""
    hooks(monkeypatch, Hook("qqq_credit_spread", [["the ledger still holds short X"]]))
    lines = asyncio.run(kf.first_pass(second_pass=False))
    assert lines == ["qqq_credit_spread: the ledger still holds short X"]
    assert sent["alerts"] == []
    assert sent["journal"] and "first pass" in sent["journal"][0][0]


def test_second_pass_alerts_what_is_still_unresolved(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", [["held"], ["an unknown close order r1"]]))
    asyncio.run(kf.first_pass(second_pass=False))
    lines = asyncio.run(kf.second_pass(delay=0))
    assert lines == ["qqq_credit_spread: an unknown close order r1"]
    assert len(sent["alerts"]) == 1
    kind, message, data = sent["alerts"][0]
    assert kind == "kill_followup" and "unknown close order r1" in message
    assert data["pass"] == 2


def test_second_pass_clean_after_a_filling_flatten_does_not_alert(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", [["still holds"], []]))
    asyncio.run(kf.first_pass(second_pass=False))
    assert asyncio.run(kf.second_pass(delay=0)) == []
    assert sent["alerts"] == []
    assert "everything reconciled" in sent["journal"][-1][0]


def test_a_crashing_hook_is_alerted_at_once_and_others_still_run(monkeypatch, sent):
    bad = Hook("qqq_credit_spread", exc=RuntimeError("broker down"))
    good = Hook("other", [["left over"]])
    hooks(monkeypatch, bad, good)
    lines = asyncio.run(kf.first_pass(second_pass=False))
    assert good.calls == 1
    assert "other: left over" in lines and any("failed (RuntimeError)" in l for l in lines)
    assert len(sent["alerts"]) == 1 and "could not check" in sent["alerts"][0][1]


def test_a_hung_hook_times_out(monkeypatch, sent):
    monkeypatch.setattr(kf, "HOOK_TIMEOUT", 0.05)
    hooks(monkeypatch, Hook("qqq_credit_spread", delay=5))
    lines = asyncio.run(kf.first_pass(second_pass=False))
    assert lines == ["qqq_credit_spread: the check timed out after 0 s"]
    assert len(sent["alerts"]) == 1


def test_the_second_pass_runs_once_a_minute_later(monkeypatch, sent):
    h = Hook("qqq_credit_spread", [[], ["late"]])
    hooks(monkeypatch, h)
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)
    waits = []

    async def fake_sleep(seconds):
        waits.append(seconds)
    monkeypatch.setattr(kf, "_sleep", fake_sleep)

    async def run():
        await kf.first_pass()
        await kf._second
    asyncio.run(run())
    assert kf.SECOND_PASS_DELAY == 60.0 and waits == [60.0] and h.calls == 2
    assert len(sent["alerts"]) == 1


_real_schedule = kf.schedule_second_pass


def test_a_new_kill_restarts_the_minute(monkeypatch):
    async def run():
        monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)
        monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 3600)
        kf.schedule_second_pass()
        first = kf._second
        kf.schedule_second_pass()
        await asyncio.sleep(0)
        assert first.cancelled() and kf._second is not first
        kf._second.cancel()
    asyncio.run(run())


def test_the_hook_list_finds_the_qqq_strategy():
    from app.strategies.registry import get_strategy
    qqq = get_strategy("qqq_credit_spread")
    assert callable(getattr(qqq, "after_kill_reconcile", None))
    assert qqq in _real_hooks()


_real_hooks = kf._hooks


def _kill_harness(monkeypatch):
    from app.engine.manager import engine_manager
    from app.routers import dashboard

    class Report:
        fully_flat = True
        flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {"fully_flat": True}

    async def kill_all(flatten=None):
        return Report()
    monkeypatch.setattr(engine_manager, "kill_all", kill_all)

    async def nothing(*a, **k):
        return None
    for name in ("_end_entry_waits", "_mark_strategies_stopped"):
        monkeypatch.setattr(dashboard, name, nothing)

    async def held(**k):
        return set()
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)

    async def closed(**k):
        return 0
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    return dashboard


@pytest.mark.asyncio
async def test_the_kill_switch_reports_the_followup(monkeypatch, sent):
    dashboard = _kill_harness(monkeypatch)
    order = []
    hook = Hook("qqq_credit_spread", [["the ledger still holds short X"]])
    real = hook.after_kill_reconcile

    async def noted():
        order.append("reconcile")
        return await real()
    hook.after_kill_reconcile = noted

    async def closed(**k):
        order.append("close_open_trades")
        return 0
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    hooks(monkeypatch, hook)
    result = await dashboard.kill_switch()
    assert result["followup"] == ["qqq_credit_spread: the ledger still holds short X"]
    assert order == ["reconcile", "close_open_trades"]     # before the ledger rows close


@pytest.mark.asyncio
async def test_the_kill_switch_survives_a_broken_followup(monkeypatch):
    dashboard = _kill_harness(monkeypatch)

    async def boom(**k):
        raise RuntimeError("x")
    monkeypatch.setattr(kf, "first_pass", boom)
    result = await dashboard.kill_switch()
    assert result["followup"] == ["kill_followup: the follow-up could not run"]
    assert result["fully_flat"] is True


def test_the_followup_itself_never_touches_the_broker():
    """ARCHITECT's K1 contract: the kill path's follow-up only calls the strategies'
    hooks (which cancel or book only their own tagged closes, tested in #188's
    test_qqq_close_hardening_kill.py) and alerts. It submits and cancels nothing itself."""
    import ast
    from pathlib import Path
    tree = ast.parse(Path(kf.__file__).read_text())
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m.startswith(("app.broker", "app.strategies.qqq_credit_spread.broker"))
                   for m in imported), imported
    called = {n.func.attr for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    # (a bare .cancel() is the second pass's own asyncio task; a broker cancel would need
    # a broker import, refused above)
    assert not called & {"submit", "submit_order", "place_order", "cancel_order",
                         "replace_order", "close_position", "flatten_all"}, called
