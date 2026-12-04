"""/api/strategies does each strategy's expensive work once, off the event loop where it
can block, skips Coming-Soon strategies, and builds the summaries concurrently.

Under heavy machine load (2026-12, load ~450) each extra subprocess or DB pass stretched
the directory from 0.3 s to 4-13 s."""
import asyncio
import inspect

import pytest

from app.services import strategy_positions
from app.strategies.base import BaseStrategy
from app.strategies.registry import list_strategies
from tests.test_strategies_architecture import DAY, SPY, client, open_fly  # noqa: F401


def _count(monkeypatch, obj, name):
    calls = []
    real = getattr(obj, name)

    async def spy_async(*a, **k):
        calls.append(a)
        return await real(*a, **k)

    def spy_sync(*a, **k):
        calls.append(a)
        return real(*a, **k)
    monkeypatch.setattr(obj, name, spy_async if inspect.iscoroutinefunction(real) else spy_sync)
    return calls


def test_holdings_are_read_once_per_tracked_strategy(client, monkeypatch):
    asyncio.run(open_fly())
    calls = _count(monkeypatch, strategy_positions, "holdings")
    body = client.get("/api/strategies").json()
    tracked = strategy_positions.tracked(list_strategies())
    keys = [a[0].key for a in calls]
    assert sorted(keys) == sorted(s.key for s in tracked)          # once each, no repeats
    spy = next(s for s in body["strategies"] if s["key"] == SPY)
    assert spy["holdings"]["open_legs"] == 4
    assert spy["session_pnl"] == spy["session"]["realized_pnl"]   # same snapshot


def test_activation_check_runs_once_per_ready_strategy(client, monkeypatch):
    seen = []
    for strat in list_strategies():
        real = strat.activation_block_reason

        def wrapped(real=real, key=strat.key):
            seen.append(key)
            return real()
        monkeypatch.setattr(strat, "activation_block_reason", wrapped)
    body = client.get("/api/strategies").json()
    ready = [s.key for s in list_strategies() if s.ready]
    assert sorted(seen) == sorted(ready)
    for row in body["strategies"]:
        assert row["activation_blocked"] == row["controls"]["blocked_reason"] or \
            row["controls"]["state"] != "blocked"


def test_detail_runs_the_activation_check_once(client, monkeypatch):
    strat = next(s for s in list_strategies() if s.key == SPY)
    seen = []
    real = strat.activation_block_reason
    monkeypatch.setattr(strat, "activation_block_reason", lambda: seen.append(1) or real())
    assert client.get(f"/api/strategies/{SPY}").status_code == 200
    assert len(seen) == 1


def test_coming_soon_strategies_skip_sizing_and_holdings(client, monkeypatch):
    soon = [s for s in list_strategies() if not s.ready]
    assert soon, "the registry lists Coming-Soon strategies"
    touched = []

    async def no_sizing(self, state):
        touched.append(self.key)
        return None
    monkeypatch.setattr(BaseStrategy, "sizing", no_sizing)
    holdings = _count(monkeypatch, strategy_positions, "tracked_holdings")
    body = client.get("/api/strategies").json()
    soon_keys = {s.key for s in soon}
    assert not soon_keys & set(touched)
    assert not soon_keys & {a[0].key for a in holdings}
    for row in body["strategies"]:
        if row["key"] in soon_keys:
            assert row["sizing"] is None and row["holdings"] is None
            assert row["controls"]["state"] == "coming_soon"


def test_summaries_are_built_concurrently(client, monkeypatch):
    """Every ready strategy's sizing must be in flight at once: each waits until all
    have started (a sequential build would time out)."""
    ready = [s for s in list_strategies() if s.ready]
    started = set()
    timed_out = []
    state = {"event": None}

    async def gated(self, st):
        if state["event"] is None:
            state["event"] = asyncio.Event()
        started.add(self.key)
        if len(started) == len(ready):
            state["event"].set()
        try:
            await asyncio.wait_for(state["event"].wait(), timeout=2)
        except asyncio.TimeoutError:
            # sizing_of() would swallow this; record it so a sequential build fails here.
            timed_out.append(self.key)
        return None
    for strat in ready:
        monkeypatch.setattr(type(strat), "sizing", gated)
    assert client.get("/api/strategies").status_code == 200
    assert started == {s.key for s in ready}
    assert timed_out == [], f"summaries ran one after another: {timed_out}"


@pytest.mark.asyncio
async def test_slow_callback_logging_setting():
    from app import main
    loop = asyncio.get_running_loop()
    was_debug, was_duration = loop.get_debug(), loop.slow_callback_duration
    try:
        main._slow_callback_logging(0)
        assert loop.get_debug() == was_debug
        main._slow_callback_logging(100)
        assert loop.get_debug() is True and loop.slow_callback_duration == 0.1
    finally:
        loop.set_debug(was_debug)
        loop.slow_callback_duration = was_duration


# --- QQQ daemon command-line check: cached per pid, never caching "unreadable" ------
@pytest.fixture
def ps(monkeypatch):
    from app.strategies.qqq_credit_spread import strategy as qs
    qs._PS_CACHE.clear()
    calls = []
    state = {"out": "python live_strategy.py --loop --live --only QQQ", "fail": False,
             "now": 1000.0}

    def run(cmd, **kw):
        calls.append(cmd[-1])
        if state["fail"]:
            raise OSError("ps unavailable")

        class R:
            stdout = state["out"]
        return R()
    monkeypatch.setattr(qs.subprocess, "run", run)
    monkeypatch.setattr(qs, "_monotonic", lambda: state["now"])
    yield qs, calls, state
    qs._PS_CACHE.clear()


def test_a_read_command_line_is_cached_per_pid(ps):
    qs, calls, state = ps
    read = qs.QqqCreditSpreadStrategy._process_command
    assert read(4242) == state["out"] and read(4242) == state["out"]
    assert calls == ["4242"]                                   # one ps for two checks
    state["now"] += qs._PS_CACHE_SECONDS + 1
    read(4242)
    assert calls == ["4242", "4242"]                           # re-read after the window


def test_a_restarted_daemon_is_read_afresh(ps):
    qs, calls, state = ps
    read = qs.QqqCreditSpreadStrategy._process_command
    read(4242)
    state["out"] = "python live_strategy.py --loop --live --alpaca-paper"
    assert "--alpaca-paper" in read(5151)                      # new pid: no stale answer
    assert calls == ["4242", "5151"]


@pytest.mark.parametrize("failure", ["raises", "empty"])
def test_an_unreadable_command_line_is_never_cached(ps, failure):
    qs, calls, state = ps
    read = qs.QqqCreditSpreadStrategy._process_command
    if failure == "raises":
        state["fail"] = True
    else:
        state["out"] = ""
    assert read(4242) is None and read(4242) is None
    assert calls == ["4242", "4242"]                           # keeps failing closed



def test_qqq_detail_spawns_ps_at_most_once(client, monkeypatch, tmp_path):
    """The QQQ detail route runs the daemon check once, and a second request within the
    cache window spawns no ps at all."""
    from app.strategies.qqq_credit_spread import strategy as qs
    strat = next(s for s in list_strategies() if s.key == "qqq_credit_spread")
    monkeypatch.setattr(type(strat), "_daemon_running", lambda self: (True, 4242))
    runs = []

    def run(cmd, **kw):
        runs.append(cmd[-1])

        class R:
            stdout = "python live_strategy.py --loop --live --only QQQ"
        return R()
    monkeypatch.setattr(qs.subprocess, "run", run)
    assert client.get("/api/strategies/qqq_credit_spread").status_code == 200
    assert runs == ["4242"]
    assert client.get("/api/strategies/qqq_credit_spread").status_code == 200
    assert client.get("/api/strategies").status_code == 200
    assert runs == ["4242"]                      # served from the 30 s cache
