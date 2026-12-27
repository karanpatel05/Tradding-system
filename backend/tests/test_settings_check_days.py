"""Whole made-up days (the recorded-day stand-ins) where the app restarts on a bad settings file
with a position open or an entry order working: what it sends after that is what it would have
sent with good settings, except that nothing new is opened."""
from __future__ import annotations

import asyncio

import pytest

from app.broker import account_mode as am
from app.broker import ledger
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
from tests.test_qqq_alpaca_recordings import _entry_order_working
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


async def _qqq_day(tmp_path, content, until_restart, finish, *, qty=1, plan=("fill",),
                   hold=True):
    """One day with a restart in it: how it ended, and every order sent after the restart."""
    with pytest.MonkeyPatch.context() as m:
        folder = tmp_path / ("good" if content is GOOD else "bad")
        folder.mkdir()
        ledger.reset_history_cache()                       # nothing from the other day
        day = await open_day(m, folder, qty=qty, plan=plan, hold=hold)
        await until_restart(day)
        start = len(day.rec.entries)
        m.setattr(get_settings(), "qqq_spread_max_contracts", qty)
        m.setattr(get_settings(), "qqq_spread_hold_to_expiry", hold)
        _qqq_restart(day, m, folder, content)
        await finish(day)
        s = await day.session()
        sent = [(e["request"]["method"], {k: v for k, v in (e["request"]["body"] or {}).items()
                                          if k != "client_order_id"})
                for e in day.rec.entries[start:]
                if e.get("request", {}).get("method") not in (None, "GET")]
        return s["status"], s["realized_pnl"], sent


def _at(*t):
    async def until(day):
        await day.until(*t)
        assert (await day.session())["status"] == "open"
    return until


def _expires(ending):
    async def finish(day):
        await day.until(16, 6)
        day.alpaca.expire(ending)
        await day.next_morning()
    return finish


async def _same_as_good(tmp_path, content, *args, **kw):
    good = await _qqq_day(tmp_path, GOOD, *args, **kw)
    assert await _qqq_day(tmp_path, content, *args, **kw) == good
    return good


@pytest.mark.asyncio
@pytest.mark.parametrize("name, ending, restart", [
    *((n, "max_loss", (11, 0)) for n in FILES), ("every setting empty", "worthless", (11, 0)),
    ("every setting empty", "between", (11, 0)), ("every setting empty", "max_loss", (15, 44)),
    ("every setting empty", "max_loss", (15, 59, 30)), ("every setting empty", "max_loss", (16, 2))])
async def test_an_open_spread_is_held_and_booked_after_a_restart(tmp_path, name, ending, restart):
    good = await _same_as_good(tmp_path, FILES[name], _at(*restart), _expires(ending))
    assert good[0] != "open"


@pytest.mark.asyncio
async def test_the_1550_close_is_still_sent_with_hold_off_and_numbers_that_clash(tmp_path):
    async def to_the_bell(day):
        await day.until(16, 6)
    status, _, sent = await _same_as_good(
        tmp_path, "QQQ_SPREAD_HOLD_TO_EXPIRY=false\nQQQ_SPREAD_CLOSE_DEADLINE_SECONDS=900\n",
        _at(11, 0), to_the_bell, hold=False)
    assert status == "closed" and sent and _opens([b for m, b in sent if m == "POST"]) == []


@pytest.mark.asyncio
async def test_a_partly_filled_entry_keeps_its_part_and_never_sends_the_rest(tmp_path):
    """1 of 3 filled when the app restarts."""
    async def finish(day):
        await day.until(11, 30)
        s = await day.session()
        assert s["status"] == "open" and s["data"]["open_qty"] == 1
        assert not [o for o in day.alpaca.orders.values()
                    if o["status"] in ("new", "accepted", "partially_filled")]
        await _expires("max_loss")(day)
    _, _, sent = await _qqq_day(tmp_path, FILES["every setting empty"], _entry_order_working,
                                finish, qty=3, plan=(1, "fill", "fill"))
    assert [m for m, _ in sent] == ["DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FILES)
async def test_no_qqq_entry_on_a_bad_file(monkeypatch, tmp_path, name):
    ledger.reset_history_cache()
    day = await open_day(monkeypatch, tmp_path)
    _qqq_restart(day, monkeypatch, tmp_path, FILES[name])
    await day.until(11, 0)
    s = await day.session()
    assert s["status"] == "skipped" and "bad settings" in s["reason"]
    assert not day.alpaca.orders and not day.runner._manage_only


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["before the entry", "just before the order"])
async def test_each_of_the_two_qqq_checks_blocks_alone(monkeypatch, tmp_path, asked):
    """The runner asks twice. Either one alone must stop the order."""
    ledger.reset_history_cache()
    day = await open_day(monkeypatch, tmp_path)
    _qqq_restart(day, monkeypatch, tmp_path, "QQQ_SPREAD_MIN_CREDIT=nan\n")
    if asked == "before the entry":
        assert "QQQ_SPREAD_MIN_CREDIT" in day.runner.entry_block()
        return
    monkeypatch.setattr(day.runner, "entry_block", lambda: None)
    await day.until(11, 0)
    s = await day.session()
    assert s["status"] == "skipped" and "QQQ_SPREAD_MIN_CREDIT" in s["reason"]
    assert not day.alpaca.orders


@pytest.mark.asyncio
async def test_bad_xsp_lines_never_block_qqq(monkeypatch, tmp_path):
    ledger.reset_history_cache()
    day = await open_day(monkeypatch, tmp_path)
    use(monkeypatch, tmp_path, "XSP_FLY_WING_WIDTH=\nXSP_FLY_MODE=live\nXSP_FLY_ENTRY_TIME=noon\n")
    assert am.entries_block_reason(xsp.KEY) and not am.entries_block_reason("qqq_credit_spread")
    await day.until(11, 0)
    assert (await day.session())["status"] == "open" and len(day.alpaca.orders) == 1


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
