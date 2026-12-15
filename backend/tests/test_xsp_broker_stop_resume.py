"""XSP broker stops across a restart and at the close (TRADING MONITOR, 2026-12-08): a
resting stop is re-adopted on resume and booked from Alpaca's readback if it fills after
the restart; the backstop racing it after a restart never sends a second buy-to-close;
and a stop still resting at the bell is read until Alpaca expires it (16:00:10 that day),
so its record ends "expired" instead of staying "working"."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
import pytest_asyncio

from app.strategies.iron_fly import store
from app.strategies.iron_fly.calendar import close_time
from tests import fly_fakes
from tests.fly_fakes import TestExec
from tests.test_iron_fly_alpaca import _crash_at
from tests.test_iron_fly_sim import SimClock, at, flat, ramp
from tests.test_xsp_broker_stops import (_app_closes, _leg, _setup, _stops,  # noqa: F401
                                         live_params)
from tests.test_xsp_fly_sim import D, KEY, XspFeed, _clean, make


@pytest_asyncio.fixture(autouse=True)
async def _db(monkeypatch):
    from app.db.base import init_db
    await init_db()
    fly_fakes.reset()

    async def never(*a, **kw):           # XSP is cash-settled: never broker expiry evidence
        raise AssertionError("XSP read broker expiry evidence")
    from app.strategies.iron_fly import expiry_evidence
    monkeypatch.setattr(expiry_evidence, "reconcile_expiry", never)
    await _clean()
    await _clear_logs()           # _clean keeps logs; these tests count this run's lines
    yield
    await _clean()
    await _clear_logs()


async def _clear_logs():
    from sqlalchemy import delete
    from app.db.base import session_scope
    from app.db.models import LogEntry
    async with session_scope() as s:
        await s.execute(delete(LogEntry).where(LogEntry.strategy_key == KEY))


async def _logs():
    from sqlalchemy import select
    from app.db.base import session_scope
    from app.db.models import LogEntry
    async with session_scope() as s:
        rows = (await s.execute(select(LogEntry).where(LogEntry.strategy_key == KEY))).scalars().all()
    return [r.message for r in rows]


@pytest.mark.asyncio
async def test_a_stop_resting_at_the_close_is_read_until_alpaca_expires_it(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))                # no stop ever triggers
    alp.day_expire_at = close_time(D) + timedelta(seconds=10)  # like 16:00:10 on 12-08
    alerts = []
    s = await make(clock, feed, live_params(monkeypatch), executor=ex, alerts=alerts).run_session(D)
    for role in ("short_call", "short_put"):
        assert _leg(s, role)["broker_stop"]["status"] == "expired", role
    msgs = await _logs()
    assert sum("expired at the close (DAY order)" in m for m in msgs) == 2
    assert not any("own stop takes over" in m for m in msgs)
    assert not any("broker_stop" in k for k, _ in alerts)     # the normal bell: no alert
    assert s["status"] not in ("open", "error"), s.get("reason")


@pytest.mark.asyncio
async def test_on_a_half_day_the_day_stops_expire_at_the_1300_close(monkeypatch):
    """ADR-0018: DAY broker stops lapse at the early close; the legs are held to the
    13:00 settlement, read at 13:01."""
    d = date(2026, 11, 27)
    clock = SimClock(at(d, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    alp.day_expire_at = close_time(d) + timedelta(seconds=10)  # 13:00:10
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(d)
    for role in ("short_call", "short_put"):
        assert _leg(s, role)["broker_stop"]["status"] == "expired", role
    assert sum("expired at the close (DAY order)" in m for m in await _logs()) == 2
    assert s["status"] == "settled", s.get("reason")
    assert s["closed_time"] <= at(d, 13, 5)


@pytest.mark.asyncio
async def test_a_slow_alpaca_expiry_never_holds_up_settlement(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    feed, ex, alp = _setup(clock, flat(600.0))
    alp.day_expire_at = close_time(D) + timedelta(minutes=5)   # after the 50 s wait
    s = await make(clock, feed, live_params(monkeypatch), executor=ex).run_session(D)
    assert s["status"] not in ("open", "error"), s.get("reason")
    assert any("still working 50s after the close" in m for m in await _logs())


@pytest.mark.asyncio
async def test_after_a_restart_a_resumed_stop_that_fills_is_booked_once(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 12, 30), 600.0, 603.5)    # the call runs through its stop
    feed, ex, alp = _setup(clock, path)
    params = live_params(monkeypatch)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock, at(D, 11, 0))
    mid = await store.get_session(KEY, D)
    call_id = _leg(mid, "short_call")["broker_stop"]["order_id"]
    n_stops = len(_stops(alp))
    clock.t = at(D, 11, 1)                                     # back up before the move
    feed2 = XspFeed(clock, path)
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] != "error", s.get("reason")
    assert len(_stops(alp)) == n_stops                         # re-adopted, never re-placed
    sc = _leg(s, "short_call")
    assert sc["broker_stop"]["order_id"] == call_id
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    assert sc["exit_time"] > at(D, 11, 1).isoformat()          # filled after the restart
    closes = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in closes) == sc["qty"]          # booked once
    assert _app_closes(alp) == []                              # no app buy-to-close


@pytest.mark.asyncio
async def test_after_a_restart_the_backstop_racing_a_fill_never_double_closes(monkeypatch):
    clock = SimClock(at(D, 9, 0))
    path = ramp(at(D, 12, 0), at(D, 12, 30), 600.0, 603.5)
    feed, ex, alp = _setup(clock, path)
    params = live_params(monkeypatch)
    await _crash_at(make(clock, feed, params, executor=ex).run_session(D), clock, at(D, 11, 0))
    alp.stops_never_trigger = True                 # the app's backstop decides first...
    real_cancel = alp.cancel

    async def cancel(oid):                         # ...but Alpaca filled it just before
        o = alp.orders[oid]
        if o["body"].get("type") == "stop_limit" and o["status"] == "new":
            bid, ask = alp._touch(o["body"]["symbol"])
            o.update(status="filled", filled_qty=o["body"]["qty"], filled_avg_price=str(ask))
        return await real_cancel(oid)
    alp.cancel = cancel
    clock.t = at(D, 11, 1)
    feed2 = XspFeed(clock, path)
    await feed2.contracts("XSP", D)
    s = await make(clock, feed2, params, executor=TestExec(feed2, clock)).run_session(D)
    assert s["status"] != "error", s.get("reason")
    sc = _leg(s, "short_call")
    assert sc["status"] == "stopped" and sc["broker_stop"]["status"] == "filled"
    closes = [f for f in s["fills"] if f["role"] == "short_call" and f["kind"] == "stop"]
    assert sum(f["qty"] for f in closes) == sc["qty"]          # exactly one close
    assert _app_closes(alp) == []                              # the app sent none
