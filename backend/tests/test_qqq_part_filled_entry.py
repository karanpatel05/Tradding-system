"""An entry of several QQQ spreads that fills in parts: each part is in the app's records as soon
as it fills, while the rest goes on working (docs/qqq-recovery-table.md, "Part-filled entry").
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio
import inspect
from datetime import timedelta, timezone

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.db import base
from app.db.models import QqqSpreadSession, TradeRecord
from app.engine import kill_followup, kill_records
from app.routers import dashboard
from app.strategies.qqq_credit_spread import store
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.qqq_alpaca_day import DAY, LONG, SHORT, open_day
from tests.test_qqq_alpaca_recordings import _never_hangs  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
FEE = 0.04                                      # per contract and fill


class Crash(BaseException):
    """The process is gone: nothing in the app can catch it."""


# --- helpers ----------------------------------------------------------------------------------
async def _day(monkeypatch, tmp_path, plan, qty):
    """The natural credit falls a cent with every order sent, so each replacement has its own."""
    day = await open_day(monkeypatch, tmp_path, plan=plan, qty=qty)
    quotes = day.feed.quotes

    async def falling(occs, expiry, max_age=30):
        down = 0.01 * len(day.alpaca.orders)
        return {o: dict(quotes[o], bid=round(0.80 - down, 2)) if o == SHORT else dict(quotes[o])
                for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", falling)
    return day


def _steady(day, monkeypatch) -> None:
    """From now on the price stays: the working order rests at its limit."""
    quotes, n = day.feed.quotes, len(day.alpaca.orders)
    bid = round(0.80 - 0.01 * (n - 1), 2)

    async def still(occs, expiry, max_age=30):
        return {o: dict(quotes[o], bid=bid) if o == SHORT else dict(quotes[o]) for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", still)


def _start(day):
    return asyncio.ensure_future(day.until(16, 6))


async def _until(day, worker, done, minutes=20) -> None:
    end = day.clock.now() + timedelta(minutes=minutes)
    while not (await done() if inspect.iscoroutinefunction(done) else done()):
        assert not worker.done(), worker.exception() if not worker.cancelled() else "cancelled"
        assert day.clock.now() < end, "it never happened"
        await day.clock.sleep(0)


async def _wait(day, worker, seconds) -> None:
    end = day.clock.now() + timedelta(seconds=seconds)
    await _until(day, worker, lambda: day.clock.now() >= end)


async def _stop(worker) -> None:
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


def _new_worker(day) -> None:
    r = day.runner

    async def alert(kind, message, data=None):
        day.alerts.append(message)

    async def log(*a, **k):
        return None
    day.runner = QqqSpreadRunner(r.key, QqqSpreadParams(max_contracts=r.p.max_contracts,
                                                        hold_to_expiry=True), r.feed, r.broker,
                                 r.clock, store=store, alert_fn=alert, log_fn=log)


def _fills(day) -> list[tuple[int, float]]:
    """What really filled: (spreads, credit) per entry order at Alpaca."""
    return [(int(o["filled_qty"]), -float(o["limit_price"])) for o in day.alpaca.orders.values()
            if o["order_class"] == "mleg" and o.get("origin") != "broker" and int(o["filled_qty"])]


async def _records() -> dict[str, tuple]:
    async with base.session_scope() as db:
        rows = [t for t in (await db.execute(select(TradeRecord))).scalars() if t.symbol != "QQQ"]
    assert len(rows) in (0, 2), "leg records opened twice"
    return {t.side: (int(t.quantity), t.entry_price, t.status, t.exit_price) for t in rows}


async def _check_books(day) -> int:
    """The records, the day's row and Alpaca say the same: quantity, credit and fees."""
    fills, legs, s = _fills(day), await _records(), await day.session()
    n, d = sum(q for q, _ in fills), s["data"]
    credit = sum(q * c for q, c in fills) / n
    assert {side: v[0] for side, v in legs.items()} == {"sell": n, "buy": n}
    assert legs["sell"][1] - legs["buy"][1] == pytest.approx(credit, abs=0.0002)
    assert (d["entry_quantity"], d["open_qty"], d["entry_fills_booked"]) == (n, n, n)
    assert d["filled_credit"] == pytest.approx(credit, abs=0.0001)
    assert d["fees"] == pytest.approx(2 * n * FEE)
    return n


async def _booked_next_morning(day, ending="max_loss") -> None:
    fills = _fills(day)
    day.alpaca.expire(ending)
    await day.next_morning()
    s = await day.session()
    lost = {"max_loss": 1, "worthless": 0}[ending]
    want = sum(q * (c - lost) * 100 for q, c in fills) - 2 * FEE * sum(q for q, _ in fills)
    assert s["status"] == "settled", s["reason"]
    assert s["realized_pnl"] == pytest.approx(want, abs=0.06)


# --- a part is recorded while the rest works --------------------------------------------------
@pytest.mark.parametrize("qty, plan", [(2, (1, "rest")), (3, (1, "rest")), (10, (3, "rest"))])
async def test_a_part_is_recorded_at_once_and_grows(monkeypatch, tmp_path, qty, plan):
    day = await _day(monkeypatch, tmp_path, plan, qty)
    worker = _start(day)
    await _until(day, worker, lambda: day.alpaca.orders)
    at = day.clock.now()

    async def recorded():
        return bool((await day.session())["data"].get("trade_ids"))
    await _until(day, worker, recorded)
    assert day.clock.now() - at < timedelta(seconds=5)
    assert await _check_books(day) == plan[0]
    s = await day.session()
    assert s["status"] == "open" and s["reason"] == f"sold {plan[0]} of {qty} @ 0.33 credit, still filling"
    assert (s["data"]["entry_target"], s["data"]["entry_working"]) == (qty, True)
    shown = await QqqCreditSpreadStrategy().session_today(DAY)
    assert (shown["entry_held"], shown["entry_wanted"], shown["entry_filling"]) == (plan[0], qty, True)
    from app.engine import reconciliation, recovery                # the app agrees with Alpaca
    snap = await reconciliation.fetch_snapshot()
    assert reconciliation.reconcile(snap["positions"], await recovery.local_open_positions()).ok

    await _until(day, worker, lambda: len(day.alpaca.orders) >= 2)     # the rest, re-priced
    _steady(day, monkeypatch)
    await _wait(day, worker, 15)                                       # one order rests now
    count, second = len(day.alpaca.orders), list(day.alpaca.orders.values())[-1]
    credit = -float(second["limit_price"])
    assert int(second["qty"]) == qty - plan[0]
    for _ in range(qty - plan[0] - 1):                                 # one more at a time
        day.alpaca.fill(second["id"], 1, {SHORT: 0.40 + credit, LONG: 0.40})
        await _wait(day, worker, 5)
        await _check_books(day)
        assert (await day.session())["data"]["entry_working"] is True
    day.alpaca.fill(second["id"], 1, {SHORT: 0.40 + credit, LONG: 0.40})
    await worker
    s = await day.session()
    assert "entry_held" not in await QqqCreditSpreadStrategy().session_today(DAY)
    assert await _check_books(day) == qty and s["data"]["entry_working"] is False
    assert len(day.alpaca.orders) == count and s["status"] == "expiry_pending"
    await _booked_next_morning(day)


async def test_the_rest_never_fills(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 60)
    await _until(day, worker, lambda: day.clock.now() >= day.start + timedelta(hours=4, minutes=31), 300)
    s = await day.session()
    assert s["reason"] == "sold 3 of 10 @ 0.33 credit" and s["data"]["entry_working"] is False
    assert not [o for o in day.alpaca.orders.values() if o["status"] == "new"]
    await worker
    assert await _check_books(day) == 3
    await _booked_next_morning(day, "worthless")


async def test_pause_keeps_the_part(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    pressed = []

    async def paused():
        return bool(pressed)
    day.runner.entries_paused_fn = paused
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 5)
    pressed.append(1)
    await worker
    assert await _check_books(day) == 3 and len(day.alpaca.orders) == 2
    await _booked_next_morning(day)


async def test_a_lost_reply_on_a_replacement(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "lost"), 10)
    await day.until(16, 6)
    assert await _check_books(day) == 10 and len(day.alpaca.orders) == 2
    await _booked_next_morning(day)


async def test_with_one_spread_none_of_this_runs(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, ("rest", "rest", "fill"), 1)
    called = []

    async def spy(*a):
        called.append(a)
    monkeypatch.setattr(day.runner, "_book_part", spy)
    await day.until(16, 6)
    s = await day.session()
    assert called == [] and "entry_target" not in s["data"] and "entry_late_fills" not in s["data"]
    assert s["status"] == "expiry_pending" and len(day.alpaca.orders) == 3


async def test_legs_that_differ_are_not_recorded_as_whole_spreads(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    real, reads = day.runner.broker.leg_quantities, []

    async def one_short(s, l):
        reads.append(1)
        sq, lq = await real(s, l)
        return sq, max(0, lq - 1)
    monkeypatch.setattr(day.runner.broker, "leg_quantities", one_short)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 300)
    assert await _records() == {}
    assert len(reads) <= 4 + 300 / 30 + 1                    # asked less and less often
    await _stop(worker)


async def test_alpaca_closes_the_part_while_the_rest_still_works(monkeypatch, tmp_path):
    """A half day's overlap: its own closing starts before the entry's deadline."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    day.clock.t = day.start.replace(hour=14, minute=55)
    day.alpaca.liquidate(0.90, 0.40, qty=3)
    second = list(day.alpaca.orders.values())[1]
    day.alpaca.fill(second["id"], 2, {SHORT: 0.71, LONG: 0.40})
    await worker
    s = await day.session()
    assert s["data"]["broker_liquidation"]["qty"] == 3 and s["data"]["open_qty"] == 2
    day.alpaca.expire("worthless")
    await day.next_morning()
    want = 3 * (33 - 50) + 2 * 31 - 5 * 0.08 - 3 * 0.08
    assert (await day.session())["realized_pnl"] == pytest.approx(want, abs=0.06)


# --- booking never disturbs the entry ---------------------------------------------------------
def _sent(day) -> list:
    return [(e["request"]["method"], e["request"]["path"].split("/")[-1][:6], e["request"]["body"] and
             (e["request"]["body"]["qty"], e["request"]["body"]["limit_price"]))
            for e in day.rec.entries if e.get("request", {}).get("method") in ("POST", "DELETE")]


@pytest.mark.parametrize("fault", ["ledger one read behind", "ledger unreadable once",
                                   "ledger hangs", "every part save fails"])
async def test_a_part_that_cannot_be_booked_waits_and_the_orders_stay_the_same(monkeypatch, tmp_path,
                                                                               fault):
    async def run(folder, broken):
        folder.mkdir()
        with pytest.MonkeyPatch.context() as m:
            from app.broker import ledger
            ledger.reset_history_cache()
            day = await _day(m, folder, (3, 4, "fill"), 10)
            real, change, opened = (day.runner.broker.leg_quantities, store.change_legs_and_save,
                                    store.open_legs_and_save)
            reads = []

            async def legs(s, l):
                reads.append(day.clock.now())
                if broken and fault.startswith("ledger one") and len(reads) == 1:
                    return 0, 0
                if broken and "once" in fault and len(reads) == 1:
                    raise httpx.ConnectError("no")
                if broken and "hangs" in fault and len(reads) == 1:
                    await asyncio.Event().wait()
                return await real(s, l)

            async def fails(sess, *a, **k):
                if sess["data"].get("entry_working"):
                    raise OSError("disk full")
                return await (change if "expected_open" in k else opened)(sess, *a, **k)
            m.setattr("app.strategies.qqq_credit_spread.runner.PART_READ_LIMIT", 0.05)
            m.setattr(day.runner.broker, "leg_quantities", legs)
            if broken and "save" in fault:
                m.setattr(store, "change_legs_and_save", fails)
                m.setattr(store, "open_legs_and_save", fails)
            await day.until(16, 6)
            assert await _check_books(day) == 10
            await _booked_next_morning(day)
            return _sent(day)
    assert await run(tmp_path / "bad", True) == await run(tmp_path / "good", False)


async def test_an_outage_over_the_end_of_the_entry_counts_every_fill_once(monkeypatch, tmp_path):
    """Nothing could be recorded while it filled, and the entry's own booking fails too: the
    day stays "entering" with all its fills listed twice, by the order and by the list."""
    day = await _day(monkeypatch, tmp_path, (3, 4, "fill"), 10)
    real, until = day.runner.broker.leg_quantities, day.start + timedelta(minutes=1)

    async def legs(s, l):
        if day.clock.now() < until:
            raise httpx.ConnectError("no")
        return await real(s, l)
    monkeypatch.setattr(day.runner.broker, "leg_quantities", legs)
    with pytest.raises(httpx.ConnectError):                      # run_forever backs off here
        await day.until(16, 6)
    s = await day.session()
    assert s["status"] == "entering" and await _records() == {}
    day.clock.t = until
    await day.until(16, 6)
    assert await _check_books(day) == 10
    await _booked_next_morning(day)


async def test_a_day_changed_by_someone_else_is_never_overwritten(monkeypatch, tmp_path):
    """P7: the worker's copy says 3 open; the stored row has moved on (Emergency stop)."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    await _stop(worker)
    mine, theirs = await day.session(), await day.session()
    theirs["data"]["open_qty"], theirs["reason"] = 0, "closed by the kill switch"
    await store.save(theirs)
    mine["data"]["entry_late_fills"].append({"id": "x", "n": 2, "px": 0.31, "legs": {}})
    before, said = await _records(), []

    async def log(message, **k):
        said.append(message)
    day.runner.log_fn = log
    await day.runner._book_fills(mine, 10, working=True)
    assert not [m for m in said if m.startswith("QQQ entry")]    # nothing was written: say nothing
    assert await _records() == before
    assert (await day.session())["reason"] == mine["reason"] == "closed by the kill switch"


# --- a crash at every write -------------------------------------------------------------------
WRITES = ("save", "open_legs_and_save", "change_legs_and_save")


async def _crash_at(monkeypatch, tmp_path, k: int, when: str, ending: str) -> bool:
    """Stop the app at its k-th write of the day, then start it again. False: no such write."""
    day = await _day(monkeypatch, tmp_path, (3, 4, 1, "rest"), 10)
    n, dead = [0], []
    cancel = day.runner.broker.cancel_confirmed

    async def cancel_unless_dead(*a, **kw):
        if dead:
            raise Crash                                       # a dead process cancels nothing
        return await cancel(*a, **kw)
    with monkeypatch.context() as m:
        for name in WRITES:
            real = getattr(store, name)

            async def write(*a, _real=real, **kw):
                if dead:
                    raise Crash
                n[0] += 1
                if n[0] == k and when == "before":
                    dead.append(1)
                    raise Crash
                out = await _real(*a, **kw)
                if n[0] == k:
                    dead.append(1)
                    raise Crash
                return out
            m.setattr(store, name, write)
        m.setattr(day.runner.broker, "cancel_confirmed", cancel_unless_dead)
        worker = asyncio.ensure_future(day.until(10, 45))
        try:
            while not worker.done():
                if len(day.alpaca.orders) >= 4:
                    _steady(day, m)
                if day.clock.now() > day.start + timedelta(minutes=2):
                    await _stop(worker)
                    return False
                await day.clock.sleep(0)
            assert isinstance(worker.exception(), Crash)
        finally:
            if not worker.done():
                await _stop(worker)
    held = sum(q for q, _ in _fills(day))
    orders = len(day.alpaca.orders)
    _new_worker(day)
    await day.until(16, 6)
    s = await day.session()
    if not held:
        # Nothing had filled: either no trade, or - when nothing was sent yet - a normal entry.
        assert s["status"] in ("skipped", "missed", "expiry_pending"), s["status"]
        return True
    assert len(day.alpaca.orders) == orders, "the rest was sent again after the restart"
    assert not [o for o in day.alpaca.orders.values() if o["status"] in ("new", "partially_filled")]
    assert await _check_books(day) == held
    assert not s["data"].get("entry_working")
    await _booked_next_morning(day, ending)
    return True


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("block", range(5))
async def test_a_crash_at_any_write_counts_every_fill_once(tmp_path, when, block):
    from app.broker import ledger
    seen = 0
    for k in range(1 + block * 8, 9 + block * 8):
        folder = tmp_path / str(k)
        folder.mkdir()
        ledger.reset_history_cache()
        with pytest.MonkeyPatch.context() as m:
            seen += await _crash_at(m, folder, k, when, "max_loss" if k % 2 else "worthless")
    assert seen or block > 1, "no write was hit: the test no longer covers the entry"


async def test_a_crash_while_a_restart_adds_a_late_fill_adds_it_once(monkeypatch, tmp_path):
    """3 recorded, 2 more filled as the app died. The next start adds the 2 and dies between
    the records and the day's row; the one after that must not add them again."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    with monkeypatch.context() as m:
        async def dead(*a, **k):
            raise Crash
        m.setattr(day.runner.broker, "cancel_confirmed", dead)
        await _stop(worker)
    day.alpaca.fill(list(day.alpaca.orders)[1], 2, {SHORT: 0.71, LONG: 0.40})
    _new_worker(day)

    def on_flush(session, *_):
        if any(isinstance(x, QqqSpreadSession) and x.data.get("open_qty") == 5 for x in session.dirty):
            raise Crash
    event.listen(Session, "before_flush", on_flush)
    try:
        with pytest.raises(Crash):
            await day.until(11, 0)
    finally:
        event.remove(Session, "before_flush", on_flush)
    assert (await _records())["sell"][0] == 3
    _new_worker(day)
    await day.until(16, 6)
    s = await day.session()
    assert await _check_books(day) == 5
    assert s["data"]["entry_target"] == 10 and s["data"]["entry_working"] is False
    await _booked_next_morning(day)


@pytest.mark.parametrize("late, closed", [(0, 0), (2, 0), (0, 1), (2, 3)])
async def test_back_only_the_next_day_with_a_part_recorded(monkeypatch, tmp_path, late, closed):
    """3 recorded; ``late`` more filled as the app died; Alpaca closed ``closed`` at 15:46."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    with monkeypatch.context() as m:
        async def dead(*a, **k):
            raise Crash
        m.setattr(day.runner.broker, "cancel_confirmed", dead)
        await _stop(worker)
    second = list(day.alpaca.orders.values())[1]
    if late:
        day.alpaca.fill(second["id"], late, {SHORT: 0.71, LONG: 0.40})
    day.clock.t = day.start.replace(hour=15, minute=46)
    if closed:
        day.alpaca.liquidate(0.90, 0.40, qty=closed)
    day.alpaca._cancel(second, "canceled")
    day.clock.t = (day.start + timedelta(days=1)).replace(hour=8, minute=0)
    _new_worker(day)
    await day.runner.startup()
    day.alpaca.expire("max_loss")
    await day.next_morning()
    n, got = 3 + late, 3 * 33 + late * 31
    want = got - 50 * closed - 100 * (n - closed) - 2 * FEE * (n + closed)
    s = await day.session()
    assert s["status"] == "settled", s["reason"]
    assert s["realized_pnl"] == pytest.approx(want, abs=0.06)


@pytest.mark.parametrize("late", [0, 2])
@pytest.mark.parametrize("back", ["16:01", "16:20"])
async def test_back_after_the_close_the_same_day(monkeypatch, tmp_path, back, late):
    """3 recorded; ``late`` more filled while the app was down; it is back only after the bell,
    and Alpaca can't read its orders at first. It waits for them only when more is held than it
    knows: never a guessed price, and never a wait for nothing."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    with monkeypatch.context() as m:
        async def dead(*a, **k):
            raise Crash
        m.setattr(day.runner.broker, "cancel_confirmed", dead)
        await _stop(worker)
    second = list(day.alpaca.orders.values())[1]
    if late:
        day.alpaca.fill(second["id"], late, {SHORT: 0.71, LONG: 0.40})
    day.alpaca._cancel(second, "canceled")
    hh, mm = map(int, back.split(":"))
    day.clock.t = day.start.replace(hour=hh, minute=mm)
    _new_worker(day)
    real, tries = day.runner.broker.cancel_confirmed, []

    async def unreadable_twice(oid, *a, **k):
        tries.append(oid)
        return None if len(tries) <= 2 else await real(oid, *a, **k)
    monkeypatch.setattr(day.runner.broker, "cancel_confirmed", unreadable_twice)
    await day.until(16, 25)
    s = await day.session()
    assert s["status"] == "expiry_pending" and s["data"]["entry_working"] is False
    assert tries == ["alp-1", "alp-2"] * (2 if late else 1) and len(day.alpaca.orders) == 2
    assert "still filling" not in s["reason"]
    assert await _check_books(day) == 3 + late
    assert len([a for a in day.alerts if "unresolved after the close" in a]) == (0 if late else 1)
    await _booked_next_morning(day)


@pytest.mark.parametrize("back", [(15, 48), (16, 0), (16, 3), (16, 6)])
@pytest.mark.parametrize("late, closed", [(0, 3), (2, 1), (2, 3), (2, 5)])
async def test_back_after_alpaca_closed_some_itself(monkeypatch, tmp_path, back, late, closed):
    """3 recorded; ``late`` more filled while the app was down, and Alpaca closed ``closed`` at
    15:46: what filled is added first, then Alpaca's closes are booked."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    with monkeypatch.context() as m:
        async def dead(*a, **k):
            raise Crash
        m.setattr(day.runner.broker, "cancel_confirmed", dead)
        await _stop(worker)
    second = list(day.alpaca.orders.values())[1]
    if late:
        day.alpaca.fill(second["id"], late, {SHORT: 0.71, LONG: 0.40})
    day.clock.t = day.start.replace(hour=15, minute=46)
    day.alpaca.liquidate(0.90, 0.40, qty=closed)
    day.alpaca._cancel(second, "canceled")
    day.clock.t = day.start.replace(hour=back[0], minute=back[1])
    _new_worker(day)
    await day.until(16, 30)
    day.alpaca.expire("max_loss")
    await day.next_morning()
    n, s = 3 + late, await day.session()
    want = 3 * 33 + late * 31 - 50 * closed - 100 * (n - closed) - 2 * FEE * (n + closed)
    assert s["status"] == ("closed" if n == closed else "settled"), s["reason"]
    assert s["realized_pnl"] == pytest.approx(want, abs=0.06)
    assert not s["data"]["entry_working"] and "still filling" not in s["reason"]


@pytest.mark.parametrize("comes", [True, False])
async def test_leg_prices_that_come_after_the_net_price(monkeypatch, tmp_path, comes):
    """The first order shows its net price first; its legs' prices only once it is cancelled, or
    never. The credit is right either way."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 5)
    real = day.runner.broker.get_order

    async def no_leg_prices(oid):
        o = await real(oid)
        if oid == "alp-1" and not (comes and o["status"] == "canceled"):
            for leg in o["legs"]:
                leg["filled_avg_price"] = None
        return o
    monkeypatch.setattr(day.runner.broker, "get_order", no_leg_prices)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    day.alpaca.fill("alp-2", 2, {SHORT: 0.71, LONG: 0.40})
    await worker
    assert await _check_books(day) == 5
    legs = await _records()                              # 3 @ 0.73/0.40 and 2 @ 0.71/0.40
    assert (legs["sell"][1], legs["buy"][1]) == ((0.722, 0.40) if comes else (0.482, 0.16))
    await _booked_next_morning(day)


async def test_a_later_read_with_the_legs_prices_is_taken():
    def read(legs):
        return {"id": "a", "filled_qty": "3", "filled_avg_price": "-0.33",
                "legs": [{"symbol": x, "filled_avg_price": p} for x, p in legs]}
    data = {}
    QqqSpreadRunner._note_fill(data, read([(SHORT, None), (LONG, None)]))
    assert data["entry_late_fills"][0]["legs"] == {}
    QqqSpreadRunner._note_fill(data, read([(SHORT, "0.73"), (LONG, "0.40")]))
    assert data["entry_late_fills"] == [{"id": "a", "n": 3, "px": 0.33,
                                         "legs": {SHORT: 0.73, LONG: 0.40}}]
    QqqSpreadRunner._note_fill(data, read([(SHORT, None), (LONG, None)]))     # never lost again
    assert data["entry_late_fills"][0]["legs"] == {SHORT: 0.73, LONG: 0.40}
    data = {"entry_late_fills": [{"id": "a", "n": 3, "px": 0.33, "legs": {}}]}
    QqqSpreadRunner._note_work_fills(data, {"filled_by": {"a": 3}, "filled_px": {
        "a": {"net": 0.33, "legs": {SHORT: 0.73, LONG: 0.40}}}})
    assert data["entry_late_fills"][0]["legs"] == {SHORT: 0.73, LONG: 0.40}


async def test_an_order_fills_once_more_after_its_cancel_was_confirmed(monkeypatch, tmp_path):
    """3 + 7 of 10, and the first order gets one more at the end: 11 are held, and said so."""
    day = await _day(monkeypatch, tmp_path, (3, "fill"), 10)
    real = day.runner.broker.leg_quantities

    async def one_more(s, l):
        if len(day.alpaca.orders) == 2 and day.alpaca.orders["alp-1"]["filled_qty"] == "3":
            day.alpaca.fill("alp-1", 1, {SHORT: 0.73, LONG: 0.40})
            day.alpaca._cancel(day.alpaca.orders["alp-1"], "canceled")
        return await real(s, l)
    monkeypatch.setattr(day.runner.broker, "leg_quantities", one_more)
    await day.until(16, 6)
    assert await _check_books(day) == 11
    assert [a for a in day.alerts if "11 spreads are held, more than the 10 wanted" in a]
    await _booked_next_morning(day)


async def test_the_last_booking_fails_with_nothing_new_to_add(monkeypatch, tmp_path):
    """The day must not say "still filling" until the close."""
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    real, failed = store.change_legs_and_save, []

    async def fails_once(sess, *a, **k):
        if not failed:
            failed.append(1)
            raise OSError("disk full")
        return await real(sess, *a, **k)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    monkeypatch.setattr(store, "change_legs_and_save", fails_once)
    with pytest.raises(OSError):                             # the worker's loop goes on after it
        await worker
    assert (await day.session())["data"]["entry_working"] is True
    await day.until(15, 2)
    s = await day.session()
    assert failed and s["reason"] == "sold 3 of 10 @ 0.33 credit" and not s["data"]["entry_working"]
    await day.until(16, 6)
    assert await _check_books(day) == 3


async def test_a_full_entry_is_not_shown_as_a_part_once_alpaca_closed_some():
    from app.strategies.qqq_credit_spread.strategy import _entry_fields
    full = {"entry_target": 10, "entry_quantity": 10, "open_qty": 6, "entry_working": False}
    assert _entry_fields(full, "open") == {}
    assert _entry_fields({**full, "entry_quantity": 5, "open_qty": 2}, "open") == {
        "entry_held": 2, "entry_wanted": 10, "entry_filling": False}


# --- Emergency stop ---------------------------------------------------------------------------
async def _kill(day, worker) -> dict:
    await _stop(worker)                                       # as the kill stops it
    from app.db.models import StrategyState
    async with base.session_scope() as db:
        (await db.get(StrategyState, day.runner.key)).status = "stopped"
    out = await dashboard.kill_switch()
    await kill_followup.second_pass(0)
    await kill_records.recheck()
    return out


@pytest.mark.parametrize("late", [0, 2])
async def test_emergency_stop_with_3_of_10_held_and_7_working(monkeypatch, tmp_path, late):
    """``late``: spreads that fill while the kill cancels the working order."""
    day = await _day(monkeypatch, tmp_path, (3, "rest", "fill"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    assert await _check_books(day) == 3
    if late:
        day.alpaca.fill(list(day.alpaca.orders)[1], late, {SHORT: 0.71, LONG: 0.40})
    out = await _kill(day, worker)
    n = 3 + late
    assert out["fully_flat"] and day.alpaca._net() == {}
    legs, s = await _records(), await day.session()
    assert {side: (v[0], v[2], v[3]) for side, v in legs.items()} == {
        "sell": (n, "closed", 0.5), "buy": (n, "closed", 0.5)}
    assert s["status"] == "closed"
    want = 3 * 33 + late * 31 - 2 * n * 2 * FEE              # both legs closed at 0.50
    assert s["realized_pnl"] == pytest.approx(want, abs=0.06)


async def test_emergency_stop_before_the_part_was_read(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "fill"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: day.alpaca.orders)
    assert (await day.session())["status"] == "entering" and await _records() == {}
    out = await _kill(day, worker)
    s = await day.session()
    assert out["fully_flat"] and s["status"] == "closed"
    assert s["realized_pnl"] == pytest.approx(3 * 33 - 3 * 4 * FEE, abs=0.06)
    async with base.session_scope() as db:       # before the kill's own orders, matched by time
        times = {t.entry_time.replace(tzinfo=timezone.utc) for t in
                 (await db.execute(select(TradeRecord))).scalars()}
    assert times == {day.start.astimezone(timezone.utc)}


async def test_emergency_stop_with_nothing_filled(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, ("rest",), 10)
    worker = _start(day)
    await _until(day, worker, lambda: day.alpaca.orders)
    await _wait(day, worker, 2)
    out = await _kill(day, worker)
    s = await day.session()
    assert out["fully_flat"] and s["status"] == "skipped" and await _records() == {}


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("fault, says", [("cancel", "could not be confirmed cancelled after the kill"),
                                         ("price", "filled at an unknown price")])
async def test_emergency_stop_reports_an_entry_order_it_cannot_settle(monkeypatch, tmp_path, fault,
                                                                      says, recorded):
    """Everything is flat, but Kill must not look finished; the alert comes a minute later."""
    day = await _day(monkeypatch, tmp_path, (3, "rest", "fill") if recorded else (3, "fill"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) >= (2 if recorded else 1))
    if recorded:
        _steady(day, monkeypatch)
        await _wait(day, worker, 10)
        day.alpaca.fill(list(day.alpaca.orders)[1], 2, {SHORT: 0.71, LONG: 0.40})
    await _stop(worker)
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    real = AlpacaSpreadBroker.cancel_confirmed

    async def cancel(self, oid, *a, **k):
        final = await real(self, oid, *a, **k)
        if fault == "cancel":
            return None
        for part in [final, *(final.get("legs") or [])]:
            part["filled_avg_price"] = None
        return final
    monkeypatch.setattr(AlpacaSpreadBroker, "cancel_confirmed", cancel)
    out = await _kill(day, worker)
    assert out["fully_flat"] and [x for x in out["followup"] if says in x]
    assert [a for a in day.alerts if says in a]


async def test_the_replacement_goes_out_before_a_part_is_booked(monkeypatch, tmp_path):
    """The part fills just before a re-price, and the ledger hangs: the rest is at Alpaca at once,
    not after the booking gave up."""
    day = await _day(monkeypatch, tmp_path, ("rest", "rest"), 10)
    real, cancel, seen = day.runner.broker.leg_quantities, day.alpaca._cancel, []

    def fill_then_cancel(o, status):
        if o["id"] == "alp-1":
            day.alpaca.fill(o["id"], 3, {SHORT: 0.73, LONG: 0.40})
        cancel(o, status)

    async def hangs_once(s, l):
        seen.append(len(day.alpaca.orders))
        if len(seen) == 1:
            await asyncio.Event().wait()
        return await real(s, l)
    monkeypatch.setattr("app.strategies.qqq_credit_spread.runner.PART_READ_LIMIT", 0.05)
    monkeypatch.setattr(day.alpaca, "_cancel", fill_then_cancel)
    monkeypatch.setattr(day.runner.broker, "leg_quantities", hangs_once)
    worker = _start(day)
    await _until(day, worker, lambda: seen)
    assert seen[0] == 2 and int(day.alpaca.orders["alp-2"]["qty"]) == 7
    assert (await day.session())["data"]["entry_late_fills"][0]["n"] == 3     # a crash finds it
    _steady(day, monkeypatch)
    await _wait(day, worker, 30)
    assert await _check_books(day) == 3
    await _stop(worker)


@pytest.mark.parametrize("late", [0, 2])
@pytest.mark.parametrize("fault", ["working_orders", "get_order"])
async def test_emergency_stop_that_reads_the_entry_only_a_minute_later(monkeypatch, tmp_path, fault,
                                                                       late):
    """The kill's first pass can't read the entry's orders, and ``late`` more had filled: by the
    second pass the kill has closed the records. They still take the fill, so the day is priced."""
    day = await _day(monkeypatch, tmp_path, (3, "rest", "fill"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    if late:
        day.alpaca.fill("alp-2", late, {SHORT: 0.71, LONG: 0.40})
    await _stop(worker)
    from app.db.models import StrategyState
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
    async with base.session_scope() as db:
        (await db.get(StrategyState, day.runner.key)).status = "stopped"
    with monkeypatch.context() as m:
        async def down(self, *a, **k):
            if fault == "get_order":
                return None
            raise httpx.ConnectError("no")
        m.setattr(AlpacaSpreadBroker, fault, down)
        out = await dashboard.kill_switch()
    assert out["fully_flat"] and out["followup"]
    await kill_followup.second_pass(0)
    await kill_records.recheck()
    n, s, legs = 3 + late, await day.session(), await _records()
    assert {side: (v[0], v[2], v[3]) for side, v in legs.items()} == {
        "sell": (n, "closed", 0.5), "buy": (n, "closed", 0.5)}
    assert s["status"] == "closed" and s["reason"].startswith("closed by the kill switch")
    assert s["realized_pnl"] == pytest.approx(3 * 33 + late * 31 - 4 * n * FEE, abs=0.06)
    assert s["data"]["entry_working"] is False


async def test_a_late_fill_never_changes_a_record_whose_exit_is_booked(monkeypatch, tmp_path):
    day = await _day(monkeypatch, tmp_path, (3, "rest"), 10)
    worker = _start(day)
    await _until(day, worker, lambda: len(day.alpaca.orders) == 2)
    _steady(day, monkeypatch)
    await _wait(day, worker, 10)
    await _stop(worker)
    async with base.session_scope() as db:
        leg = (await db.execute(select(TradeRecord).where(TradeRecord.side == "buy"))).scalar_one()
        leg.status, leg.exit_price = "closed", 0.20
    s = await day.session()
    s["data"]["unsettled"] = []
    s["data"]["entry_late_fills"].append({"id": "alp-2", "n": 2, "px": 0.31,
                                          "legs": {SHORT: 0.71, LONG: 0.40}})
    await store.save(s)
    for _ in range(2):
        await day.runner._fold_entry(await day.session(), 5)
    s, legs = await day.session(), await _records()
    assert (legs["sell"][0], legs["buy"][0], s["data"]["open_qty"]) == (3, 3, 3)
    assert len([a for a in day.alerts if "not in the booked position" in a]) == 1
