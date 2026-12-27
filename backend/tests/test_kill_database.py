"""Emergency stop and the app's own database. A task cancelled in the middle of a read used to
leave the database locked, so Kill could save no record and sent no closing order."""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time

import aiosqlite.core
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.broker import ledger
from app.db import base
from app.engine import kill_followup, trader_lock
from app.engine.manager import engine_manager
from app.routers import dashboard
from tests import test_alpaca_requests_xsp as xsp
from tests.qqq_alpaca_day import KEY as QQQ
from tests.qqq_alpaca_day import open_day
from tests.test_iron_fly_sim import at, flat, ramp

pytestmark = pytest.mark.usefixtures("armed")


# --- the cause: a half-read cursor keeps the lock --------------------------------------------------
@pytest.mark.parametrize("factory, locked", [(sqlite3.Connection, True), (base._Connection, False)])
def test_closing_a_connection_ends_its_half_read_cursors(tmp_path, factory, locked):
    """What a cancelled read leaves: a cursor somebody still points to, on a closed connection."""
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("create table t(x)")
        c.executemany("insert into t values (?)", [(i,) for i in range(5000)])
        c.commit()
    reader = sqlite3.connect(path, factory=factory)
    cursor = reader.cursor()
    cursor.execute("select x from t")
    assert cursor.fetchone() == (0,)
    reader.close()
    with contextlib.closing(sqlite3.connect(path, timeout=0.05)) as writer:
        writer.execute("insert into t values (1)")
        if locked:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.commit()
        else:
            writer.commit()
    del cursor


def test_the_apps_engine_uses_it():
    assert base.connect_args("sqlite+aiosqlite:///x.db")["factory"] is base._Connection
    assert base.connect_args("postgresql+asyncpg://x") == {}

    async def kind():
        async with base.engine.connect() as c:
            raw = await c.get_raw_connection()
            return type(raw.driver_connection._conn)
    assert asyncio.run(kind()) is base._Connection


@pytest.mark.asyncio
async def test_a_save_cancelled_at_any_moment_never_blocks_the_next_one(tmp_path, monkeypatch):
    # A cancel that lands while a connection returns to SQLAlchemy's pool costs a slot. One Kill or
    # Stop is one cancel; the hundreds here need room.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/b.db", max_overflow=1000,
                                 connect_args={**base.connect_args("sqlite"), "timeout": 0.5})
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    async with engine.begin() as c:
        await c.execute(text("create table zz(id integer primary key, v int)"))

    async def save(v):
        async with base.session_scope() as s:
            await s.execute(text("select count(*) from zz"))
            await s.execute(text("insert into zz(v) values (:v)"), {"v": v})
    cancelled = 0
    for n in range(300):
        task = asyncio.ensure_future(save(1))
        for _ in range(n % 45):
            await asyncio.sleep(0)
        cancelled += not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await save(2)                                            # raised "database is locked"
    assert cancelled > 100
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_same_on_the_apps_own_engine():
    """Not a test's engine: what the app itself opens, with its own session_scope."""
    async with base.engine.begin() as c:
        await c.execute(text("create table if not exists zz_cancel(id integer primary key, v int)"))

    async def save(v):
        async with base.session_scope() as s:
            await s.execute(text("select count(*) from zz_cancel"))
            await s.execute(text("insert into zz_cancel(v) values (:v)"), {"v": v})
    try:
        for n in range(45):                  # one cancel at each moment: see the slots above
            task = asyncio.ensure_future(save(1))
            for _ in range(n):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await save(2)
    finally:
        async with base.engine.begin() as c:
            await c.execute(text("drop table zz_cancel"))
        await base.engine.dispose()


# --- a cancel stays a cancel -----------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["close", "rollback and close"])
@pytest.mark.parametrize("while_", ["reading", "rolling back"])
async def test_a_cancel_is_never_replaced_by_a_cleanup_error(tmp_path, monkeypatch, broken, while_):
    """Else a worker takes it for an ordinary error, waits and starts another round after Kill."""
    from sqlalchemy.ext.asyncio import AsyncSession
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/c.db",
                                 connect_args=base.connect_args("sqlite"))
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    inside = asyncio.Event()
    real_close = AsyncSession.close

    async def failing_close(self):
        await real_close(self)
        raise RuntimeError("close failed")

    async def rollback(self):
        if while_ == "rolling back":
            inside.set()
            await asyncio.sleep(30)
        raise RuntimeError("rollback failed")
    monkeypatch.setattr(AsyncSession, "close", failing_close)
    if "rollback" in broken or while_ == "rolling back":
        monkeypatch.setattr(AsyncSession, "rollback", rollback)

    async def work():
        async with base.session_scope() as s:
            await s.execute(text("select 1"))
            if while_ == "rolling back":
                raise ValueError("an ordinary error first")
            inside.set()
            await asyncio.sleep(30)
    task = asyncio.ensure_future(work())
    await inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_ordinary_error_still_comes_through_as_it_is():
    with pytest.raises(ValueError, match="mine"):
        async with base.session_scope():
            raise ValueError("mine")


# --- Kill at every database step -------------------------------------------------------------------
class Step:
    """Says when the ``n``-th database step since ``arm`` is under way."""

    def __init__(self, monkeypatch) -> None:
        self.count, self.n, self.reached = 0, None, asyncio.Event()
        real = aiosqlite.core.Connection._execute

        async def execute(conn, fn, *args, **kw):
            self.count += 1
            if self.count == self.n:
                self.reached.set()
            return await real(conn, fn, *args, **kw)
        monkeypatch.setattr(aiosqlite.core.Connection, "_execute", execute)

    def arm(self, n) -> None:
        self.count, self.n = 0, n
        self.reached.clear()


async def _press(step, worker, act="kill") -> tuple[dict | None, float]:
    """Kill, pressed while that step runs. None: the worker ended first."""
    waiting = asyncio.ensure_future(step.reached.wait())
    await asyncio.wait({waiting, worker}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if not step.reached.is_set():
        return None, 0.0
    began = time.monotonic()
    out = (await dashboard.kill_switch() if act == "kill"
           else {"stopped": await engine_manager.stop_worker(QQQ)})
    kill_followup.reset_state()
    return out, time.monotonic() - began


QQQ_PARTS = {"entry": ((10, 29, 59), (10, 31), True), "hold": ((10, 40), (11, 0), True),
             "close": ((15, 49, 50), (15, 56), False),
             "after the close": ((16, 3, 50), (16, 6), True)}


async def _qqq(tmp_path, part, n, act="kill", start=None):
    begin, end, hold = QQQ_PARTS[part]
    start = start or begin
    with pytest.MonkeyPatch.context() as m:
        folder = tmp_path / f"{part}{n}"
        folder.mkdir()
        ledger.reset_history_cache()
        m.setattr(trader_lock, "is_observer", lambda: False)
        day = await open_day(m, folder, hold=hold)
        await day.until(*start)
        step = Step(m)
        step.arm(n)
        await engine_manager.start_worker(QQQ, day.until(*end))
        out, took = await _press(step, engine_manager._tasks[QQQ], act)
        if act == "stop" and out is not None:
            # What Stop leaves: the next save must work at once.
            began = time.monotonic()
            async with base.session_scope() as s:
                await s.execute(text("update strategy_state set status = 'stopped'"))
            took += time.monotonic() - began
        await base.engine.dispose()
        return out, took, day.alpaca._net(), step.count


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["entry", "hold", "close"])
async def test_kill_closes_qqq_at_every_database_step(tmp_path, part):
    pressed = 0
    for n in range(1, 400):
        out, took, net, _ = await _qqq(tmp_path, part, n)
        if out is None:
            break
        pressed += 1
        assert net == {} and out["fully_flat"], (part, n, net, out["flatten"])
        assert out["strategies_stopped"] == [QQQ] and took < 5, (part, n, took)
    assert 5 < pressed < 399, "the part never ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["entry", "after the close"])
async def test_stop_never_leaves_the_database_locked(tmp_path, part):
    """The Stop and Pause buttons cancel the worker too."""
    pressed = 0
    for n in range(1, 400):
        out, took, _, _ = await _qqq(tmp_path, part, n, act="stop")
        if out is None:
            break
        pressed += 1
        assert took < 2, (part, n, took)
    assert 5 < pressed < 399


# In "close" the app's own stop buys the call back, a few seconds after 11:11.
XSP_PARTS = {"entry": (at(xsp.D, 9, 44, 58), at(xsp.D, 9, 46), flat(600.2)),
             "hold": (at(xsp.D, 10, 0), at(xsp.D, 10, 10), flat(600.2)),
             "close": (at(xsp.D, 11, 10, 58), at(xsp.D, 11, 11, 6),
                       ramp(at(xsp.D, 11, 0), at(xsp.D, 11, 20), 600.0, 603.5))}


async def _xsp(tmp_path, part, n):
    start, end, path = XSP_PARTS[part]
    with pytest.MonkeyPatch.context() as m:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/{part}{n}.db",
                                     connect_args=base.connect_args("sqlite"))
        m.setattr(base, "engine", engine)
        m.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        await base.init_db()
        m.setattr(trader_lock, "is_observer", lambda: False)
        day = xsp.Day(m, path)
        day.alpaca.at_mid = True
        day.alpaca.stops_never_trigger = part == "close"
        try:
            await day.to(start)
            for right, strike in (("C", 610), ("P", 590)):       # still bid, so Kill sells them
                day.feed.overrides[day.feed.sym(xsp.D, right, strike)] = lambda t: (0.10, 0.14)
            step = Step(m)
            step.arm(n)
            engine_manager._tasks[xsp.KEY] = day.task
            running = asyncio.ensure_future(day.to(end))
            out, took = await _press(step, running)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            return out, took, await day.alpaca.positions()
        finally:
            engine_manager._tasks.pop(xsp.KEY, None)
            await day.stop()
            await engine.dispose()


@pytest.mark.asyncio
async def test_the_close_part_holds_the_stops_order(tmp_path):
    with pytest.MonkeyPatch.context() as m:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/c.db",
                                     connect_args=base.connect_args("sqlite"))
        m.setattr(base, "engine", engine)
        m.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        await base.init_db()
        start, end, path = XSP_PARTS["close"]
        day = xsp.Day(m, path)
        day.alpaca.at_mid = day.alpaca.stops_never_trigger = True
        try:
            await day.to(start)
            before = len(day.alpaca.bodies)
            await day.to(end)
            assert {b["position_intent"] for b in day.alpaca.bodies[before:]} == {"buy_to_close"}
        finally:
            await day.stop()
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("part", XSP_PARTS)
async def test_kill_closes_xsp_at_every_database_step(tmp_path, part):
    pressed = 0
    for n in range(1, 400):
        out, took, held = await _xsp(tmp_path, part, n)
        if out is None:
            break
        pressed += 1
        assert held == {} and out["fully_flat"], (part, n, held, out["flatten"])
        assert took < 8, (part, n, took)
    assert 5 < pressed < 399, "the part never ended"
