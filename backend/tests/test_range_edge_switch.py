"""Range-edge's switch once nothing is missing any more (ADR-0032): it stays off until the user
turns it on, needs a cap and a share for that, and its Start, Pause and restarts leave main alone.
The days are made up (tests/qqq_two_day.py), with the real routes, engine and Pause."""
from __future__ import annotations

import asyncio
from time import monotonic

import pytest
from fastapi import HTTPException
from sqlalchemy import delete

from app import main as app_main
from app.broker import account_mode as am
from app.db import base
from app.db.models import StrategyState
from app.engine import entry_block, trader_lock
from app.engine.manager import engine_manager
from app.routers import strategies as routes
from app.services import fund_allocation as fa
from app.strategies import registry
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from app.strategies.qqq_range_edge import gate as G
from app.strategies.qqq_range_edge import strategy as S
from tests.qqq_two_day import _who, two_day

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
KEYS = {"main": "qqq_credit_spread", "edge": "qqq_range_edge"}
EDGE = KEYS["edge"]


async def status(who="edge"):
    async with base.session_scope() as db:
        row = await db.get(StrategyState, KEYS[who])
        return row and row.status


async def share(edge):
    await fa.save_percents({"xsp_iron_fly": 0.0, KEYS["main"]: 100.0 - edge, EDGE: edge})
    fa._known = None


def new_process():
    """What only lives in memory is gone after a restart."""
    entry_block._blocked.clear()
    entry_block._numbers.clear()


async def boot():
    await registry.seed_strategy_state()
    await app_main._resume_active_workers()


@pytest.fixture
def day(monkeypatch, tmp_path):
    """A two-strategy day whose workers are started and paused by the app's own routes."""
    before = am.db_caps()
    made = []

    async def open_(**kw):
        two = await two_day(monkeypatch, tmp_path, **kw)
        made.append(two)
        new_process()
        monkeypatch.setattr(trader_lock, "is_observer", lambda: False)
        monkeypatch.setattr(trader_lock, "observer_reason", lambda: None)
        monkeypatch.setattr(QqqCreditSpreadStrategy, "activation_block_reason", lambda self: None)
        monkeypatch.setattr(fa, "_known", None)      # nothing read yet, as after a start
        await share(40.0)
        monkeypatch.setattr(S, "NOT_READY", ())      # what this version has: the test below
        caps = am.strategy_cap                       # these days run as paper, where its cap is always 0
        monkeypatch.setattr(am, "strategy_cap", lambda key, saved=None: (
            1 if key == EDGE and not am.is_live() else caps(key, saved)))
        async with base.session_scope() as db:       # only what a Start saves counts here
            await db.execute(delete(StrategyState))
        await registry.seed_strategy_state()

        def build(who):
            def runner(self):
                r = two.runners[who]()
                r.entries_paused_fn = self._entries_paused
                if who == "edge":
                    r.gate.facts = G.Facts()           # the real ones: who runs, who is paused
                loop = r.run_forever

                async def run_forever(**kw):
                    _who.set(who)
                    two.clock.tasks[who] = asyncio.current_task()
                    await loop(**kw)
                r.run_forever = run_forever
                return r
            return runner
        monkeypatch.setattr(QqqCreditSpreadStrategy, "build_runner", build("main"))
        monkeypatch.setattr(S.QqqRangeEdgeStrategy, "build_runner", build("edge"))
        return two
    yield open_
    am.set_db_caps(before)
    new_process()


async def on(two, *who):
    for w in who:
        two.clock.tasks.pop(w, None)
        await routes.activate(KEYS[w])
        await begun(two, w)


async def begun(two, w):
    since = monotonic()                               # real time: a slow database takes more steps
    while w not in two.clock.tasks:
        assert monotonic() - since < 10, f"{w} never began"
        await asyncio.sleep(0)


async def pause(two, w, *until):
    two.clock.start("pause", routes.stop(KEYS[w]))
    await two.until(*until)
    task = two.clock.tasks.pop("pause")
    assert task.done(), "the pause takes too long"
    return task.result()


async def off(two):
    for w in ("edge", "main"):
        await engine_manager.stop_worker(KEYS[w])
        two.clock.tasks.pop(w, None)


# --- off until the user turns it on --------------------------------------------------------------
@pytest.mark.parametrize("saved", [None, "idle", "stopped"])
async def test_it_is_off_after_the_update_and_after_every_restart(day, saved):
    """With a cap and a share it could trade; still only a Start turns it on."""
    two = await day()
    async with base.session_scope() as db:
        await db.execute(delete(StrategyState).where(StrategyState.key == EDGE))
        if saved:
            db.add(StrategyState(key=EDGE, name="old name", ready=True, status=saved))
    for _ in range(2):
        await boot()
        assert not engine_manager.is_running(EDGE) and await status() == (saved or "idle")
    assert two.alpaca.seen == []


@pytest.mark.parametrize("caps, percent, why", [
    ({EDGE: 0}, 40.0, "Its cap is 0"), ({}, 40.0, "Its cap is 0"), (None, 40.0, "Its cap is 0"),
    ({EDGE: 1}, 0.0, "is 0%"), ({EDGE: 1}, None, "can't be read yet")])
async def test_start_is_refused_without_a_cap_or_a_share_and_when_one_cant_be_read(
        day, monkeypatch, caps, percent, why):
    two = await day()
    monkeypatch.setattr(am, "is_live", lambda: True)      # paper has no caps
    am.set_db_caps(caps)
    if percent is None:
        async def fails():
            raise OSError("database is locked")
        monkeypatch.setattr(fa, "get_percents", fails)
    else:
        await share(percent)
    with pytest.raises(HTTPException) as err:
        await routes.activate(EDGE)
    assert err.value.status_code == 409 and why in err.value.detail
    assert not engine_manager.is_running(EDGE) and await status() == "idle" and two.alpaca.seen == []


BOTH_BOOKED = 'BOOKS_CLOSES_FOR = ("qqq_credit_spread", "qqq_range_edge")\n'
GONE = "EMERGENCY_STOP_REMOVED = True\n"
BOTH_FOUND = 'LOST_ORDERS_FOR = ("qqq_credit_spread", "qqq_range_edge")\n'


def a_version(folder, books, stop, lost=BOTH_FOUND):
    """An app folder with only the three files the switch looks into; None: the file isn't there."""
    for name, code in (("strategies/qqq_credit_spread/hand_closes.py", books), ("routers/dashboard.py", stop),
                       ("strategies/qqq_credit_spread/runner.py", lost)):
        if code is not None:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(code)
    return folder


@pytest.mark.parametrize("books", [
    None, '"""For main alone, as in 7424ba88."""\nCHECKED = ("open", "closing")\n',
    'BOOKS_CLOSES_FOR = ("qqq_credit_spread",)\n', '# BOOKS_CLOSES_FOR = ("qqq_range_edge",)\n',
    'BOOKS_CLOSES_FOR = "qqq_range_edge"\n', "BOOKS_CLOSES_FOR = QQQ_RECORD_KEYS\n", "BOOKS_CLOSES_FOR = (\n"])
async def test_it_refuses_while_its_own_closes_at_alpaca_arent_booked(tmp_path, books):
    assert S._missing(a_version(tmp_path, books, GONE)) == ("booking of a spread closed at Alpaca",)


@pytest.mark.parametrize("stop", [
    None, "@router.post('/kill')\nasync def kill_switch(): ...\n", "EMERGENCY_STOP_REMOVED = False\n",
    "EMERGENCY_STOP_REMOVED = 1\n", "# EMERGENCY_STOP_REMOVED = True\n",
    "def f():\n    EMERGENCY_STOP_REMOVED = True\n"])
async def test_it_refuses_while_the_old_emergency_stop_is_there(tmp_path, stop):
    assert S._missing(a_version(tmp_path, BOTH_BOOKED, stop)) == ("removal of the old Emergency stop on the server",)


@pytest.mark.parametrize("lost", [
    None, "LANDS_WITHIN = 20.0\n",                       # range-edge's own part has that one already
    'LOST_ORDERS_FOR = ("qqq_credit_spread",)\n', '# LOST_ORDERS_FOR = ("qqq_range_edge",)\n',
    'LOST_ORDERS_FOR = "qqq_range_edge"\n', "LOST_ORDERS_FOR = True\n", "LOST_ORDERS_FOR = (\n",
    'def f():\n    LOST_ORDERS_FOR = ("qqq_range_edge",)\n'])
async def test_it_refuses_while_an_order_that_lands_late_can_be_missed(tmp_path, lost):
    assert S._missing(a_version(tmp_path, BOTH_BOOKED, GONE, lost)) == (
        "finding an entry order that lands after a lost reply",)


async def test_this_version_has_all_three():
    assert S.NOT_READY == S._missing() == ()


async def test_with_all_three_in_the_version_nothing_is_missing(tmp_path):
    assert S._missing(a_version(tmp_path, BOTH_BOOKED, GONE)) == ()


@pytest.mark.parametrize("parts, why", [
    ((None, GONE, BOTH_FOUND), "booking of a spread closed at Alpaca"),
    ((BOTH_BOOKED, GONE, "LANDS_WITHIN = 20.0\n"), "finding an entry order that lands after a lost reply")])
async def test_on_a_version_without_one_of_them_it_refuses_and_names_it(day, monkeypatch, tmp_path, parts, why):
    """The switch belongs on top of those parts; without one, Start and a saved "on" do nothing."""
    assert S.NOT_READY == S._missing()                  # no other place decides it
    two = await day()
    monkeypatch.setattr(S, "NOT_READY", S._missing(a_version(tmp_path / "older", *parts)))
    with pytest.raises(HTTPException) as err:
        await routes.activate(EDGE)
    assert err.value.status_code == 409 and why in err.value.detail
    async with base.session_scope() as db:
        (await db.get(StrategyState, EDGE)).status = "scanning"
    await boot()
    assert not engine_manager.is_running(EDGE) and await status() == "idle" and two.alpaca.seen == []


async def test_one_spread_is_the_most_while_part_fills_arent_recorded(monkeypatch):
    """Why ``NOT_READY`` can be empty: no saved cap gives it, or main, a second spread."""
    monkeypatch.setattr(am, "is_live", lambda: True)
    before = am.db_caps()
    try:
        am.set_db_caps({KEYS["main"]: 5, EDGE: 5})
        assert [am.strategy_cap(k) for k in KEYS.values()] == [am.capped(k, 5) for k in KEYS.values()] == [1, 1]
    finally:
        am.set_db_caps(before)
    from app.routers import strategy_caps as address
    assert [address.qqq_keys.QQQ_MOST, EDGE in address.qqq_keys.QQQ_KEYS] == [1, True]      # a higher one is refused


@pytest.mark.parametrize("edge, why", [(40.0, None), (0.0, "Its share of the money is 0%")])
async def test_after_a_restart_its_card_knows_the_share(day, monkeypatch, edge, why):
    await day()
    await share(edge)                                    # saved, and this process hasn't read it
    reads, real = [], fa.get_percents

    async def counted():
        reads.append(1)
        return await real()
    monkeypatch.setattr(fa, "get_percents", counted)
    for _ in range(2):
        blocked = next(s for s in (await routes.list_all())["strategies"] if s["key"] == EDGE)["activation_blocked"]
        assert why in blocked if why else blocked is None
    assert len(reads) >= 1 and fa.known_percent(EDGE) == edge
    monkeypatch.setattr(fa, "_known", None)              # its own page, first after a restart
    assert (await routes.detail(EDGE))["activation_blocked"] == blocked


async def test_a_share_that_cant_be_read_never_blanks_the_list(day, monkeypatch):
    await day()

    async def broken():
        raise OSError("database is locked")
    monkeypatch.setattr(fa, "_known", None)
    monkeypatch.setattr(fa, "get_percents", broken)
    found = {s["key"]: s for s in (await routes.list_all())["strategies"]}
    assert KEYS["main"] in found and "can't be read yet" in found[EDGE]["activation_blocked"]


# --- on, traded, paused, on again ------------------------------------------------------------------
async def test_on_traded_paused_and_on_again(day):
    two = await day()
    try:
        await on(two, "main", "edge")
        await two.until(10, 40)
        assert await two.status() == {"main": "open", "edge": "open"}
        out = await pause(two, "edge", 10, 41)
        assert out["status"] == "exiting" and await status() == "exiting"       # it holds a spread
        with pytest.raises(HTTPException) as err:
            await routes.activate(EDGE)
        assert err.value.status_code == 409 and "Finishing" in err.value.detail
        for w in ("main", "edge"):
            two.feeds[w].spot_price = 652.0
        await two.until(16, 6)
        assert [o["status"] for o in two.alpaca.ours("edge")] == ["filled"]      # held, never closed
        assert not engine_manager.is_running(EDGE) and await status() == "stopped"
        assert engine_manager.is_running(KEYS["main"]) and await status("main") == "scanning"
        await on(two, "edge")
        await two.until(16, 30)
        assert engine_manager.is_running(EDGE) and await status() == "scanning"
        assert len(two.alpaca.ours("main")) == len(two.alpaca.ours("edge")) == 1
    finally:
        await off(two)


async def test_paused_before_its_entry_and_on_again_the_same_day_it_trades_once(day):
    two = await day()
    try:
        await on(two, "main", "edge")
        assert (await pause(two, "edge", 10, 28, 30))["status"] == "stopped"
        assert engine_manager.is_running(KEYS["main"])
        await two.until(10, 29)
        await on(two, "edge")
        await two.until(10, 40)
        assert await two.status() == {"main": "open", "edge": "open"}
        assert len(two.alpaca.ours("main")) == len(two.alpaca.ours("edge")) == 1
    finally:
        await off(two)


# --- Pause of one leaves the other ------------------------------------------------------------------
@pytest.mark.parametrize("paused, other", [("edge", "main"), ("main", "edge")])
async def test_pause_of_one_leaves_the_others_order_and_worker(day, paused, other):
    two = await day(main=("rest",), edge=("rest",))
    try:
        await on(two, "main", "edge")
        await two.until(10, 33)
        out = await pause(two, paused, 10, 34)
        assert out["entry"]["order"] == "cancelled" and not out["entry"]["held"]
        sent = len(two.alpaca.ours(paused))            # the first one and its new prices
        assert sent and {o["status"] for o in two.alpaca.ours(paused)} == {"canceled"}
        assert two.alpaca.ours(other)[-1]["status"] == "new"
        assert engine_manager.is_running(KEYS[other]) and await status(other) == "scanning"
        assert entry_block.blocked(KEYS[paused]) and not entry_block.blocked(KEYS[other])
        await two.until(10, 36)
        assert len(two.alpaca.ours(paused)) == sent and await status(paused) == "stopped"
        await on(two, paused)                         # its day is over: on, but no second entry
        await two.until(10, 50)
        assert len(two.alpaca.ours(paused)) == sent and engine_manager.is_running(KEYS[paused])
    finally:
        await off(two)


async def test_going_back_to_this_version_is_allowed_with_a_spread_held():
    """The way-back check reads the line from the code; the restarts below show that it is true."""
    from pathlib import Path

    from scripts import range_edge_rollback as R
    file, line = R.MANAGES
    code = (Path(R.__file__).resolve().parents[2] / file).read_text()
    assert line in (ln.split("#")[0].rstrip() for ln in code.splitlines()) and S.MANAGES_RANGE_EDGE is True


# --- a restart while it is on -----------------------------------------------------------------------
@pytest.mark.parametrize("at", [(10, 28, 30), (10, 30, 40), (10, 33, 0), (11, 0, 0)])
@pytest.mark.parametrize("plan", ["fill", "rest"])
async def test_a_restart_while_on_goes_on_and_sends_nothing_twice(day, at, plan):
    two = await day(edge=(plan,))
    try:
        await on(two, "main", "edge")
        await two.until(*at)
        await off(two)                                # as a restart: cancelled where they are
        new_process()
        await two.until(at[0], at[1], at[2] + 15)
        await boot()
        for w in ("main", "edge"):
            await begun(two, w)
        assert await status() == await status("main") == "scanning"
        await two.until(11, 10)
        working = [o for o in two.alpaca.ours("edge") if o["status"] in ("new", "filled")]
        assert len(working) <= 1 and len(two.alpaca.ours("main")) == 1
        if plan == "fill":
            assert await two.status() == {"main": "open", "edge": "open"} and len(two.alpaca.ours("edge")) == 1
    finally:
        await off(two)


async def test_a_restart_after_a_pause_leaves_it_off(day):
    two = await day()
    try:
        await on(two, "main", "edge")
        await pause(two, "edge", 10, 28, 30)
        await off(two)
        new_process()
        await boot()
        await begun(two, "main")
        assert not engine_manager.is_running(EDGE) and await status() == "stopped"
        await two.until(10, 40)
        assert two.alpaca.ours("edge") == [] and (await two.status())["main"] == "open"
    finally:
        await off(two)


# --- the old Emergency stop route ------------------------------------------------------------------
async def post(path):
    """One POST to the whole app, straight to it: httpx belongs to the stand-in Alpaca here."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    await app_main.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                        "root_path": "", "client": ("testclient", 1), "server": ("testserver", 80),
                        "headers": [(b"host", b"testserver"), (b"origin", b"http://testserver")]}, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


async def saved_rows():
    """Everything the trading tables hold."""
    async with base.engine.connect() as db:
        return {t.name: (await db.execute(t.select())).fetchall() for t in base.Base.metadata.sorted_tables}


async def test_the_old_emergency_stop_route_does_nothing_while_both_are_held(day):
    """Its bookkeeping knew only main. The switch may go live only on a version where it is gone."""
    two = await day()
    try:
        await on(two, "main", "edge")
        await two.until(10, 40)
        assert await two.status() == {"main": "open", "edge": "open"}
        requests, rows = len(two.alpaca.seen), await saved_rows()
        assert await post("/api/kill") == 410
        assert len(two.alpaca.seen) == requests and await saved_rows() == rows
        assert all(engine_manager.is_running(k) for k in KEYS.values())
        assert not entry_block.blocked(KEYS["main"]) and not entry_block.blocked(EDGE)
    finally:
        await off(two)
