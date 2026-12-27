"""Whole made-up days (the recorded-day stand-ins) where the app restarts on a bad settings file
with a position open or an entry order working: what it sends after that is what it would have
sent with good settings, except that nothing new is opened."""
from __future__ import annotations

import asyncio

import pytest

from app.broker import account_mode as am
from app.config import get_settings
from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor, AlpacaPort
from app.strategies.iron_fly.params import IronFlyParams
from app.strategies.iron_fly.runner import IronFlyRunner
from app.strategies.qqq_credit_spread import runner as qqq_runner
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests import test_alpaca_requests_xsp as xsp
from tests.qqq_alpaca_day import open_day
from tests.test_alpaca_requests_xsp import _db  # noqa: F401  (fixture: XSP's own database)
from tests.test_iron_fly_sim import at, flat, ramp
from tests.test_settings_check import FILES, use

pytestmark = pytest.mark.usefixtures("armed")
D = xsp.D
GOOD = None


def _orders(bodies) -> list[dict]:
    return [{k: v for k, v in b.items() if k != "client_order_id"} for b in bodies]


def _opens(bodies) -> list[dict]:
    legs = lambda b: b.get("legs") or [b]                               # noqa: E731
    return [b for b in bodies
            if any(str(x.get("position_intent")).endswith("_to_open") for x in legs(b))]


# --- XSP ------------------------------------------------------------------------------------------
async def _xsp_restart(day, monkeypatch, tmp_path, content) -> None:
    """The worker ends; a new one starts as the app would build it from the settings."""
    await day.stop()
    if content is not GOOD:
        use(monkeypatch, tmp_path, content)
        assert am.entries_block_reason(xsp.KEY)
    old = day.runner
    params = IronFlyParams.for_xsp()
    day.runner = IronFlyRunner(xsp.KEY, params, day.feed,
                               AlpacaFlyExecutor(AlpacaPort(xsp.KEY), day.feed, day.clock),
                               day.clock, equity_fn=old.equity_fn)
    day.task = None


async def _xsp_open_fly(monkeypatch, tmp_path, content, finish):
    path = ramp(at(D, 11, 0), at(D, 11, 20), 600.0, 603.5)
    with monkeypatch.context() as m:
        day = xsp.Day(m, path)
        day.alpaca.stops_never_trigger = True                 # the app's own stop must act
        try:
            s = await day.to(at(D, 10, 0))
            assert s["status"] == "open"
            before = len(day.alpaca.bodies)
            await _xsp_restart(day, m, tmp_path, content)
            out = await finish(day)
            return out, _orders(day.alpaca.bodies[before:])
        finally:
            await day.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FILES)
async def test_an_open_fly_keeps_its_stops_after_a_restart(monkeypatch, tmp_path, name):
    async def stopped(day):
        s = await day.to(at(D, 11, 30))
        return {l["role"]: (l["status"], l.get("stop_level")) for l in s["legs"]}
    legs, sent = await _xsp_open_fly(monkeypatch, tmp_path, FILES[name], stopped)
    assert legs["short_call"][0] == "stopped" and legs["short_put"][0] == "open"
    assert [b for b in sent if b.get("position_intent") == "buy_to_close"]
    assert _opens(sent) == []


@pytest.mark.asyncio
async def test_an_open_fly_sends_the_same_orders_as_with_good_settings(monkeypatch, tmp_path):
    async def stopped(day):
        s = await day.to(at(D, 11, 30))
        return {l["role"]: l["status"] for l in s["legs"]}
    from app.db import base
    good = await _xsp_open_fly(monkeypatch, tmp_path, GOOD, stopped)
    async with base.engine.begin() as c:                        # the second day starts empty
        await c.run_sync(base.Base.metadata.drop_all)
        await c.run_sync(base.Base.metadata.create_all)
    bad = await _xsp_open_fly(monkeypatch, tmp_path, FILES["every setting empty"], stopped)
    assert bad == good and good[1]


@pytest.mark.asyncio
async def test_kill_closes_an_open_fly_on_bad_settings(monkeypatch, tmp_path):
    from app.engine.manager import engine_manager
    from app.routers.dashboard import kill_switch

    async def kill(day):
        await day.to(at(D, 10, 30))
        monkeypatch.setitem(engine_manager._tasks, xsp.KEY, day.task)
        out = await kill_switch()
        held = await day.alpaca.positions()
        return out["flatten"]["ok"], [s for s, q in held.items() if q < 0]
    (ok, shorts), sent = await _xsp_open_fly(monkeypatch, tmp_path,
                                             FILES["every setting empty"], kill)
    assert ok and shorts == [] and sent and _opens(sent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FILES)
async def test_an_open_fly_is_settled_and_trued_up_after_a_restart(monkeypatch, tmp_path, name):
    day = xsp.Day(monkeypatch, ramp(at(D, 15, 50), at(D, 16, 0), 600.0, 602.3))
    day.alpaca.day_expire_at = at(D, 16, 0)
    try:
        assert (await day.to(at(D, 10, 0)))["status"] == "open"
        await _xsp_restart(day, monkeypatch, tmp_path, FILES[name])
        s = await day.to(at(D, 20, 0))
        assert s["status"] == "settled" and s["settlement_price"] == pytest.approx(602.3)
        day.alpaca.activities = xsp._rows(s, 602.28)
        s = await day.to(at(xsp.NEXT, 8, 5))
        assert s["reconciliation"]["settlement"]["status"] == "adjusted"
    finally:
        await day.stop()


@pytest.mark.asyncio
async def test_a_working_xsp_entry_is_cancelled_after_a_restart(monkeypatch, tmp_path):
    day = xsp.Day(monkeypatch, flat(600.2))
    day.alpaca.may_fill = lambda o: False                       # it rests
    try:
        await day.to(at(D, 9, 45, 3))
        assert _opens(day.alpaca.bodies)
        before = len(day.alpaca.bodies)
        await _xsp_restart(day, monkeypatch, tmp_path, FILES["every setting empty"])
        s = await day.to(at(D, 9, 55))
        assert day.alpaca.bodies[before:] == []
        assert not [o for o in day.alpaca.orders.values() if o["status"] in xsp._OPEN]
        assert s["status"] not in ("open", "entering")
    finally:
        await day.stop()


@pytest.mark.asyncio
async def test_a_saved_xsp_entry_wait_ends_with_nothing_sent(monkeypatch, tmp_path):
    """The day waits for clean data at 10:00; the app restarts on a bad file."""
    day = xsp.Day(monkeypatch, flat(600.2))
    day.feed.spot_stale_until = at(D, 11, 0)
    try:
        assert (await day.to(at(D, 10, 0)))["status"] == "waiting"
        await _xsp_restart(day, monkeypatch, tmp_path, FILES["every setting empty"])
        s = await day.to(at(D, 11, 30))                         # clean again since 11:00
        assert s["status"] == "skipped" and "bad settings" in s["reason"]
        assert day.alpaca.bodies == []
    finally:
        await day.stop()


@pytest.mark.asyncio
async def test_no_xsp_entry_on_a_bad_file_and_qqqs_bad_line_does_not_matter(monkeypatch, tmp_path):
    for content, opens in ((FILES["mode live"], False), ("QQQ_SPREAD_PIN_BAND=\n", True)):
        from app.db import base
        async with base.engine.begin() as c:
            await c.run_sync(base.Base.metadata.drop_all)
            await c.run_sync(base.Base.metadata.create_all)
        with monkeypatch.context() as m:
            day = xsp.Day(m, flat(600.2))
            use(m, tmp_path, content)
            try:
                s = await day.to(at(D, 9, 55))
                assert bool(_opens(day.alpaca.bodies)) is opens
                assert (s["status"] == "skipped") is not opens
                assert opens or "XSP_FLY_MODE" in s["reason"]
            finally:
                await day.stop()


# --- QQQ ------------------------------------------------------------------------------------------
def _qqq_restart(day, monkeypatch, tmp_path, content) -> None:
    if content is not GOOD:
        use(monkeypatch, tmp_path, content)
        assert am.entries_block_reason("qqq_credit_spread")
    r = day.runner

    async def quiet(*a, **k):
        return None
    day.runner = qqq_runner.QqqSpreadRunner(
        r.key, QqqSpreadParams.from_settings(), r.feed, r.broker, r.clock, store=r.store,
        alert_fn=quiet, log_fn=quiet)


async def _qqq_held(tmp_path, content, ending):
    with pytest.MonkeyPatch.context() as m:
        folder = tmp_path / ("good" if content is GOOD else "bad")
        folder.mkdir()
        day = await open_day(m, folder)
        await day.until(11, 0)
        assert (await day.session())["status"] == "open"
        start = len(day.rec.entries)
        _qqq_restart(day, m, folder, content)
        await day.until(16, 6)
        day.alpaca.expire(ending)
        await day.next_morning()
        s = await day.session()
        sent = [e["request"] for e in day.rec.entries[start:]
                if e.get("request", {}).get("method") not in (None, "GET")]
        return s["status"], s["realized_pnl"], sent


@pytest.mark.asyncio
@pytest.mark.parametrize("name, ending", [
    *((n, "max_loss") for n in FILES), ("every setting empty", "worthless"),
    ("every setting empty", "between")])
async def test_an_open_spread_is_held_and_booked_after_a_restart(tmp_path, name, ending):
    good = await _qqq_held(tmp_path, GOOD, ending)
    assert await _qqq_held(tmp_path, FILES[name], ending) == good
    assert good[0] != "open"


@pytest.mark.asyncio
async def test_kill_closes_an_open_spread_on_bad_settings(monkeypatch, tmp_path):
    from app.routers import dashboard
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    _qqq_restart(day, monkeypatch, tmp_path, FILES["every setting empty"])
    assert (await dashboard.kill_switch())["fully_flat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("plan, status", [(("rest", "fill"), "skipped"), (("lost", "fill"), "open")])
async def test_an_entry_in_flight_is_cancelled_or_managed_after_a_restart(monkeypatch, tmp_path,
                                                                          plan, status):
    day = await open_day(monkeypatch, tmp_path, plan=plan)
    worker = asyncio.ensure_future(day.until(11, 0))
    while not day.alpaca.orders:
        assert not worker.done()
        await day.clock.sleep(0)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    before = len(day.alpaca.orders)
    _qqq_restart(day, monkeypatch, tmp_path, FILES["every setting empty"])
    await day.until(11, 30)
    assert len(day.alpaca.orders) == before                       # nothing new was opened
    assert (await day.session())["status"] == status
    assert not [o for o in day.alpaca.orders.values() if o["status"] in ("new", "accepted")]


def test_the_test_settings_are_restored():
    assert get_settings().bad_settings() == [] and get_settings().bad_lines() == []
