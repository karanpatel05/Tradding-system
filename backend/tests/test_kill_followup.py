"""K1: the kill switch's post-flatten reconcile (each strategy's after_kill_reconcile)."""
from __future__ import annotations

import asyncio

import pytest

from app.engine import kill_followup as kf

pytestmark = pytest.mark.usefixtures("armed")        # these press Kill (ADR-0029)

_real_schedule = kf.schedule_second_pass
_real_hooks = kf._hooks
_REAL_RESTARTED = kf._restarted
_REAL_SNAPSHOT = kf._snapshot


class Hook:
    def __init__(self, key, results=None, exc=None, delay=0.0):
        self.key = key
        self.results = list(results or [[]])
        self.exc = exc
        self.delay = delay
        self.calls = 0
        self.active = 0
        self.max_active = 0

    async def after_kill_reconcile(self):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.exc:
                raise self.exc
            return self.results[min(self.calls - 1, len(self.results) - 1)]
        finally:
            self.active -= 1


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


@pytest.fixture(autouse=True)
def _not_restarted(monkeypatch):
    async def no(key):
        return False
    monkeypatch.setattr(kf, "_restarted", no)

    async def snap(keys):
        return None
    monkeypatch.setattr(kf, "_snapshot", snap)


def hooks(monkeypatch, *hs):
    monkeypatch.setattr(kf, "_hooks", lambda: list(hs))


async def _first(**kw):
    pairs = await kf.first_pass(second_pass=False, **kw)
    if kf._bg:
        await asyncio.gather(*list(kf._bg))         # the background alert sends
    return [line for line, _ in pairs]


async def _pairs(**kw):
    pairs = await kf.first_pass(second_pass=False, **kw)
    if kf._bg:
        await asyncio.gather(*list(kf._bg))
    return pairs


def test_the_timings_are_pinned():
    assert kf.HOOK_TIMEOUT == 20.0 and kf.SECOND_PASS_DELAY == 60.0
    assert kf.ALERT_TIMEOUT == 10.0


def test_a_hung_alert_gives_up(monkeypatch):
    async def hang(kind, message, data=None):
        await asyncio.sleep(3600)
    from app.services import alerts
    monkeypatch.setattr(alerts, "send_alert", hang)
    monkeypatch.setattr(kf, "ALERT_TIMEOUT", 0.05)
    asyncio.run(asyncio.wait_for(kf._send_alert("x", {}), timeout=2))   # returns, no hang


def test_clean_reconcile_reports_nothing(monkeypatch, sent):
    h = Hook("qqq_credit_spread")
    hooks(monkeypatch, h)
    assert asyncio.run(_first()) == []
    assert h.calls == 1 and sent["alerts"] == [] and sent["journal"] == []


def test_each_line_says_whether_it_was_alerted(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", [["the ledger still holds X",
                                                    "close order o1 is still working"]]),
          Hook("other", exc=RuntimeError("x")))
    pairs = asyncio.run(_pairs())
    assert pairs == [("qqq_credit_spread: the ledger still holds X", False),
                     ("qqq_credit_spread: close order o1 is still working", True),
                     ("other: the check failed (RuntimeError)", True)]


def test_a_ledger_still_holding_waits_for_the_second_pass(monkeypatch, sent):
    """The flatten's own close may still be filling: no alert on the first pass."""
    hooks(monkeypatch, Hook("qqq_credit_spread",
                            [["the app's ledger still holds short X / long Y"]]))
    lines = asyncio.run(_first())
    assert lines == ["qqq_credit_spread: the app's ledger still holds short X / long Y"]
    assert sent["alerts"] == []
    assert sent["journal"] and "first pass" in sent["journal"][0][0]


@pytest.mark.parametrize("line", ["close ref c1: cancel not confirmed",
                                  "close ref c2 is unknown (lookup failed)"])
def test_a_live_or_unknown_close_is_alerted_at_once(monkeypatch, sent, line):
    hooks(monkeypatch, Hook("qqq_credit_spread", [[line, "the ledger still holds short X"]]))
    asyncio.run(_first())
    assert len(sent["alerts"]) == 1
    kind, message, data = sent["alerts"][0]
    assert kind == "kill_followup" and line in message and "still holds" not in message


def test_second_pass_alerts_what_is_still_unresolved(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", [["still holds"], ["still holds short X"]]))
    asyncio.run(_first())
    lines = asyncio.run(kf.second_pass(delay=0))
    assert lines == ["qqq_credit_spread: still holds short X"]
    assert len(sent["alerts"]) == 1 and sent["alerts"][0][2]["pass"] == 2


def test_second_pass_clean_after_a_filling_flatten_does_not_alert(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", [["still holds"], []]))
    asyncio.run(_first())
    assert asyncio.run(kf.second_pass(delay=0)) == []
    assert sent["alerts"] == []
    assert "everything reconciled" in sent["journal"][-1][0]


def test_the_second_pass_skips_a_strategy_started_again(monkeypatch, sent):
    h = Hook("qqq_credit_spread", [["still holds"], ["would cancel o2"]])
    hooks(monkeypatch, h)
    asyncio.run(_first())

    async def yes(key):
        return True
    monkeypatch.setattr(kf, "_restarted", yes)
    assert asyncio.run(kf.second_pass(delay=0)) == []
    assert h.calls == 1                                   # never touched the new day


def _real_restarted_with(monkeypatch, *, running=False, now=None, at_kill=None,
                         read_fails=False):
    from app.engine.manager import engine_manager
    monkeypatch.setattr(kf, "_restarted", _REAL_RESTARTED)
    monkeypatch.setattr(engine_manager, "is_running", lambda key: running)

    async def status(key):
        if read_fails:
            raise RuntimeError("database is locked")
        return now
    monkeypatch.setattr(kf, "_status", status)
    kf._at_kill.clear()
    if at_kill is not None:
        kf._at_kill.update(at_kill)
    return asyncio.run(kf._restarted("qqq_credit_spread"))


def test_restarted_compares_with_the_status_at_the_kill(monkeypatch):
    k = "qqq_credit_spread"
    assert _real_restarted_with(monkeypatch, now="idle", at_kill={k: "idle"}) is False
    assert _real_restarted_with(monkeypatch, now="stopped", at_kill={k: "stopped"}) is False
    assert _real_restarted_with(monkeypatch, now="active", at_kill={k: "stopped"}) is True
    assert _real_restarted_with(monkeypatch, now="stopped", at_kill={}) is True   # no snapshot
    assert _real_restarted_with(monkeypatch, running=True, now="stopped",
                                at_kill={k: "stopped"}) is True                  # M06
    assert _real_restarted_with(monkeypatch, read_fails=True,
                                at_kill={k: "stopped"}) is True                  # M07


def test_an_idle_strategy_still_holding_is_alerted_on_the_second_pass(monkeypatch, sent):
    """Idle at the kill (not flipped to stopped): still re-checked, still alerted."""
    k = "qqq_credit_spread"
    hooks(monkeypatch, Hook(k, [["the ledger still holds X"], ["the ledger still holds X"]]))
    from app.engine.manager import engine_manager
    monkeypatch.setattr(kf, "_restarted", _REAL_RESTARTED)
    monkeypatch.setattr(kf, "_snapshot", _REAL_SNAPSHOT)
    monkeypatch.setattr(engine_manager, "is_running", lambda key: False)

    async def status(key):
        return "idle"
    monkeypatch.setattr(kf, "_status", status)
    asyncio.run(_first())
    assert asyncio.run(kf.second_pass(delay=0)) == [f"{k}: the ledger still holds X"]
    assert len(sent["alerts"]) == 1


def test_a_crashing_hook_is_alerted_at_once_and_others_still_run(monkeypatch, sent):
    bad = Hook("qqq_credit_spread", exc=RuntimeError("broker down"))
    good = Hook("other", [["left over"]])
    hooks(monkeypatch, bad, good)
    lines = asyncio.run(_first())
    assert good.calls == 1
    assert "other: left over" in lines and any("failed (RuntimeError)" in l for l in lines)
    assert len(sent["alerts"]) == 1


def test_a_hook_raising_cancelled_never_breaks_the_pass(monkeypatch, sent):
    hooks(monkeypatch, Hook("qqq_credit_spread", exc=asyncio.CancelledError()))
    lines = asyncio.run(_first())
    assert lines == ["qqq_credit_spread: the check was cancelled"]


def test_a_slow_hook_is_never_cancelled_and_the_next_pass_waits_on_it(monkeypatch, sent):
    """It may be between a booking's two writes: report it, don't cancel it."""
    monkeypatch.setattr(kf, "HOOK_TIMEOUT", 0.05)
    h = Hook("qqq_credit_spread", [["still holds"]], delay=0.2)
    hooks(monkeypatch, h)

    async def run():
        first = [line for line, _ in await kf.first_pass(second_pass=False)]
        task = kf._running["qqq_credit_spread"]
        assert not task.done() and not task.cancelled()
        monkeypatch.setattr(kf, "HOOK_TIMEOUT", 1.0)
        second = await kf.second_pass(delay=0)
        return first, second, task
    first, second, task = asyncio.run(run())
    assert first == ["qqq_credit_spread: the check is still running after 0 s"]
    assert second == ["qqq_credit_spread: still holds"]
    assert h.calls == 1 and task.done() and not task.cancelled()   # the same task


def test_two_kills_never_reconcile_at_the_same_time(monkeypatch, sent):
    h = Hook("qqq_credit_spread", [[]], delay=0.05)
    hooks(monkeypatch, h)

    async def run():
        await asyncio.gather(kf.first_pass(second_pass=False),
                             kf.first_pass(second_pass=False))
    asyncio.run(run())
    assert h.max_active == 1


def test_a_new_kill_cancels_the_pending_second_pass_first(monkeypatch, sent):
    h = Hook("qqq_credit_spread", [[]], delay=0.05)
    hooks(monkeypatch, h)
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)

    async def run():
        monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 0)
        await kf.first_pass()                    # schedules a second pass at once
        pending = kf._second
        await asyncio.sleep(0.01)                # the second pass is mid-hook now
        await kf.first_pass(second_pass=False)   # a new kill
        assert pending.cancelled() or pending.done()
        await asyncio.sleep(0.1)
    asyncio.run(run())
    assert h.max_active == 1


def test_the_second_pass_runs_once_a_minute_later(monkeypatch, sent):
    h = Hook("qqq_credit_spread", [[], ["still holds X"]])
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
    assert waits == [60.0] and h.calls == 2 and len(sent["alerts"]) == 1


def test_shutdown_drops_the_pending_second_pass(monkeypatch):
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)

    async def run():
        monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 3600)
        kf.schedule_second_pass()
        pending = kf._second
        await kf.shutdown()
        return pending
    pending = asyncio.run(run())
    assert pending.cancelled() and kf._second is None


def test_the_hook_list_finds_the_qqq_strategy():
    from app.strategies.registry import get_strategy
    qqq = get_strategy("qqq_credit_spread")
    assert callable(getattr(qqq, "after_kill_reconcile", None))
    found = _real_hooks()
    assert qqq in found
    assert all(callable(getattr(s, "after_kill_reconcile", None)) for s in found)
    from app.strategies.registry import list_strategies
    without = [s for s in list_strategies() if not hasattr(s, "after_kill_reconcile")]
    assert without and not any(s in found for s in without)   # e.g. the XSP fly


def _kill_harness(monkeypatch, order):
    from app.engine.manager import engine_manager
    from app.routers import dashboard

    class Report:
        fully_flat = True
        flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {"fully_flat": True}

    async def kill_all(flatten=None):
        order.append("kill_all")
        return Report()
    monkeypatch.setattr(engine_manager, "kill_all", kill_all)

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(dashboard, "_end_entry_waits", nothing)

    async def stopped():
        order.append("stopped")
        return ["qqq_credit_spread"]
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", stopped)

    async def held(**k):
        return set()
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)

    async def closed(**k):
        order.append("close_open_trades")
        return 0
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    return dashboard


@pytest.mark.asyncio
async def test_the_kill_switch_stops_then_reconciles_then_closes_the_ledger(monkeypatch,
                                                                          sent):
    order, calls = [], []
    dashboard = _kill_harness(monkeypatch, order)
    real = kf.first_pass

    async def spy(**kw):
        calls.append(kw)
        order.append("reconcile")
        return await real(second_pass=False)
    monkeypatch.setattr(kf, "first_pass", spy)
    hooks(monkeypatch, Hook("qqq_credit_spread", [["the ledger still holds short X",
                                                    "close order o1 state unknown"]]))
    result = await dashboard.kill_switch()
    assert result["followup"] == ["qqq_credit_spread: the ledger still holds short X",
                                  "qqq_credit_spread: close order o1 state unknown"]
    assert result["followup_alerted"] == [False, True]          # explicit, not wording
    assert result["followup_recheck"] is False      # the spy ran without a second pass
    assert result["strategies_stopped"] == ["qqq_credit_spread"]
    assert order == ["kill_all", "stopped", "reconcile", "close_open_trades"]
    assert calls == [{}]                         # the default: with its second pass


@pytest.mark.asyncio
async def test_the_kill_switch_survives_a_broken_followup(monkeypatch):
    dashboard = _kill_harness(monkeypatch, [])

    async def boom(**k):
        raise RuntimeError("x")
    monkeypatch.setattr(kf, "first_pass", boom)
    scheduled = []
    monkeypatch.setattr(kf, "schedule_second_pass", lambda: scheduled.append(1))
    sent = []

    async def alert(kind, message, data=None):
        sent.append(kind)
    from app.services import alerts
    monkeypatch.setattr(alerts, "send_alert", alert)
    result = await dashboard.kill_switch()
    await asyncio.gather(*list(kf._bg))
    assert result["followup"] == ["kill_followup: the follow-up could not run"]
    assert result["followup_alerted"] == [True]
    assert result["fully_flat"] is True
    assert sent == ["kill_followup"] and scheduled == [1]   # alerted, re-checked later


@pytest.mark.asyncio
async def test_the_reply_says_when_a_recheck_is_pending(monkeypatch, sent):
    dashboard = _kill_harness(monkeypatch, [])
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)
    monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 3600)
    hooks(monkeypatch, Hook("qqq_credit_spread", [[]]))
    result = await dashboard.kill_switch()
    assert result["followup"] == [] and result["followup_recheck"] is True
    kf.cancel_second_pass()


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



# --------------------------------------------------------------------------- review round 2

def test_cancelling_the_second_pass_never_cancels_a_running_hook(monkeypatch, sent):  # M24
    monkeypatch.setattr(kf, "HOOK_TIMEOUT", 0.02)
    hooks(monkeypatch, Hook("qqq_credit_spread", [[]], delay=0.2))
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)

    async def run():
        monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 0)
        await kf.first_pass(second_pass=False)           # leaves the hook running
        hook_task = kf._running["qqq_credit_spread"]
        kf.schedule_second_pass()
        await asyncio.sleep(0.01)                        # the second pass waits on it
        kf.cancel_second_pass()
        await asyncio.sleep(0)
        assert not hook_task.cancelled()
        await hook_task
        return hook_task
    task = asyncio.run(run())
    assert task.done() and not task.cancelled()


def test_first_pass_cancels_a_pending_second_pass_before_its_hooks(monkeypatch, sent):  # M02
    h = Hook("qqq_credit_spread", [[]])
    hooks(monkeypatch, h)
    monkeypatch.setattr(kf, "schedule_second_pass", _real_schedule)

    async def run():
        monkeypatch.setattr(kf, "SECOND_PASS_DELAY", 3600)
        kf.schedule_second_pass()
        pending = kf._second
        seen = {}
        real = h.after_kill_reconcile

        async def noted():
            seen["cancelled"] = pending.cancelling() > 0 or pending.cancelled()
            return await real()
        h.after_kill_reconcile = noted
        await kf.first_pass(second_pass=False)
        return seen
    assert asyncio.run(run()) == {"cancelled": True}


@pytest.mark.asyncio
async def test_a_hung_alert_never_delays_the_kill_reply(monkeypatch):            # M11
    dashboard = _kill_harness(monkeypatch, [])

    async def hang(kind, message, data=None):
        await asyncio.sleep(3600)
    from app.services import alerts
    monkeypatch.setattr(alerts, "send_alert", hang)
    hooks(monkeypatch, Hook("qqq_credit_spread", [["close order o1 state unknown"]]))
    import time
    started = time.monotonic()
    result = await dashboard.kill_switch()
    assert time.monotonic() - started < 1.0
    assert result["followup_alerted"] == [True]
    for t in list(kf._bg):
        t.cancel()


@pytest.mark.asyncio
async def test_a_failed_stop_mark_never_skips_the_rest_of_the_kill(monkeypatch):
    order, sent_kinds = [], []
    dashboard = _kill_harness(monkeypatch, order)

    async def raising():
        order.append("stopped-raise")
        raise RuntimeError("database is locked")
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", raising)

    async def alert(kind, message, data=None):
        sent_kinds.append((kind, message))
    from app.services import alerts
    monkeypatch.setattr(alerts, "send_alert", alert)
    real = kf.first_pass

    async def spy(**kw):
        order.append("reconcile")
        return await real(second_pass=False)
    monkeypatch.setattr(kf, "first_pass", spy)
    hooks(monkeypatch, Hook("qqq_credit_spread", [[]]))
    result = await dashboard.kill_switch()
    await asyncio.gather(*list(kf._bg))
    assert order == ["kill_all", "stopped-raise", "reconcile", "close_open_trades"]
    assert result["strategies_stopped"] is None
    assert any("could not be marked stopped" in m for _, m in sent_kinds)


def test_shutdown_waits_for_a_running_hook_then_cancels(monkeypatch, sent):
    """Checked inside the loop: asyncio.run's own teardown would cancel leftovers."""
    monkeypatch.setattr(kf, "HOOK_TIMEOUT", 0.01)
    monkeypatch.setattr(kf, "SHUTDOWN_WAIT", 0.3)
    quick = Hook("qqq_credit_spread", [[]], delay=0.1)     # still running at shutdown
    slow = Hook("other", [[]], delay=5)
    hooks(monkeypatch, quick, slow)

    async def run():
        await kf.first_pass(second_pass=False)
        tq, ts = kf._running["qqq_credit_spread"], kf._running["other"]
        assert not tq.done() and not ts.done()
        await kf.shutdown()
        await asyncio.sleep(0)
        return (tq.done() and not tq.cancelled()), ts.cancelled()
    quick_finished, slow_cancelled = asyncio.run(run())
    assert quick_finished                                # given the time to finish
    assert slow_cancelled                                # then cancelled
