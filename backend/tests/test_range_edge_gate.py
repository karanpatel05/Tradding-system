"""strategies/qqq_range_edge/gate.py: the runner's four questions. Made-up facts, no account."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from app import qqq_keys
from app.broker import account_mode, alpaca_client, ledger
from app.qqq_keys import QQQ_BOTH
from app.services import strategy_caps
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.entry_gate import GO, NO, WAIT, Own, Said
from app.strategies.qqq_range_edge import gate as G
from tests.test_feed_mix import Jump
from tests.test_qqq_spread_runner import DAY, PLAN, FakeClock, day_bars

BARS = day_bars()                               # a first hour from 648.40 up to 650.60
MAINS, _ = L.first_hour_signal(BARS, PLAN)      # sells the 650 put
LOW = 646.0                                     # a lower low, so that nothing has to move


class _JumpingLoops(asyncio.DefaultEventLoopPolicy):
    """Each test's loop has a clock that jumps to the next timer, so the speed of the machine
    decides nothing: neither whether an answer fits the gate's limit, nor how long it took."""

    def new_event_loop(self):
        clock = Jump()
        loop = asyncio.SelectorEventLoop(clock)
        loop.jumping = clock
        loop.time = lambda: 1000.0 + clock.passed
        return loop


@pytest.fixture(scope="module")
def event_loop_policy():
    return _JumpingLoops()


@pytest_asyncio.fixture(autouse=True)
async def _one_clock(monkeypatch):
    """``time.monotonic``, which the gate and these tests read, goes by the loop's clock too."""
    if (clock := getattr(asyncio.get_running_loop(), "jumping", None)) is not None:
        monkeypatch.setattr(time, "monotonic", lambda: 1000.0 + clock.passed)


def signal(**change) -> dict:
    return {**MAINS.to_dict(), "first_hour_low": LOW, **change}


class Facts:
    def __init__(self, status="open", running=True, **data) -> None:
        self.day = {"status": status, "data": {"signal": signal(), "sized_qty": 1,
                                               "entry_quantity": 1, **data}} if status else None
        self.running, self.xsp, self.power = running, None, 10_000.0
        self.orders, self.held, self.limit = [], {}, (True, 2)
        self.paused = False
        self.asked: list[str] = []
        self.fail: dict[str, object] = {}       # name -> an exception, or seconds to take

    async def _read(self, name, value):
        self.asked.append(name)
        how = self.fail.get(name)
        if isinstance(how, Exception):
            raise how
        if how:
            await asyncio.sleep(how)
        return value

    def main_running(self):
        return self.running

    async def main_day(self, day):
        assert day == DAY
        return await self._read("main", self.day)

    async def main_paused(self):
        return await self._read("paused", self.paused)

    async def xsp_status(self, day):
        return await self._read("xsp", self.xsp)

    async def buying_power(self):
        return await self._read("power", self.power)

    async def open_orders(self):
        return await self._read("orders", self.orders)

    async def positions(self):
        return await self._read("positions", self.held)

    async def both_limit(self):
        return await self._read("limit", self.limit)


async def no_bars():
    raise AssertionError("the bars are only for a day on which main has no signal")


async def bars():
    return BARS


def make(facts, minutes=2.0):
    return G.RangeEdgeGate(FakeClock(PLAN.entry + timedelta(minutes=minutes)), facts)


async def mine(facts=None) -> L.Signal:
    return (await make(facts or Facts()).signal(PLAN, no_bars)).signal


# --- the strikes --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_its_signal_is_mains_first_hour_with_its_own_strikes():
    got = await make(Facts()).signal(PLAN, no_bars)
    assert got.said.decision == GO and got.moved_by == 0
    s = got.signal
    assert (s.short_strike, s.long_strike) == (646.0, 645.0)
    assert (s.short_symbol, s.long_symbol) == ("QQQ261123P00646000", "QQQ261123P00645000")
    assert (s.right, s.session_date, s.spot_at_entry) == ("P", "2026-11-23", MAINS.spot_at_entry)


@pytest.mark.asyncio
async def test_it_moves_out_of_mains_way_and_says_so():
    got = await make(Facts(signal=signal(first_hour_low=649.5))).signal(PLAN, no_bars)
    assert (got.signal.short_strike, got.moved_by) == (648.0, 1) and "1 further out" in got.said.reason


@pytest.mark.asyncio
async def test_it_waits_for_main_until_1031_and_for_the_xsp_fly_longer():
    entering = Facts("entering", entry_quantity=0)
    early = await make(entering, 0.5).signal(PLAN, no_bars)
    assert early.said == Said(WAIT, "the main spread goes first") and early.signal is None
    assert (await make(entering, 1.0).signal(PLAN, no_bars)).said.decision == GO
    assert (await make(Facts("open"), 0.2).signal(PLAN, no_bars)).said.decision == GO    # main is done
    fly = Facts()
    fly.xsp = "entering"
    assert "XSP" in (await make(fly, 60).signal(PLAN, no_bars)).said.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("status, running, minutes, want", [
    ("skipped", True, 2, GO), ("missed", True, 12, GO), (None, False, 11, GO),
    ("pending", True, 2, WAIT), (None, True, 11, WAIT), (None, False, 9, WAIT), ("open", True, 2, WAIT)])
async def test_without_a_signal_of_mains_it_works_it_out_once_main_cannot(status, running, minutes, want):
    facts = Facts(status, running, signal=None)
    got = await make(facts, minutes).signal(PLAN, bars)
    assert got.said.decision == want, got.said
    if want == GO:
        assert got.signal.short_strike == 648.0 and "worked out here" in got.said.reason


@pytest.mark.asyncio
async def test_it_says_when_main_is_paused_before_its_entry():
    for status in ("pending", None):
        f = Facts(status)
        plain = (await make(f).signal(PLAN, no_bars)).said
        f.paused = True
        said = (await make(f).signal(PLAN, no_bars)).said
        assert said.decision == plain.decision == WAIT and "is paused" in said.reason
        f.fail["paused"] = RuntimeError("locked")
        assert (await make(f).signal(PLAN, no_bars)).said == plain
    f = Facts()                                             # its entry is over: a pause is no matter
    f.paused = True
    assert (await make(f).signal(PLAN, no_bars)).said.decision == GO


@pytest.mark.asyncio
@pytest.mark.parametrize("status, want", [("stopped", True), ("exiting", True), ("active", False), (None, False)])
async def test_the_pause_is_read_from_mains_saved_state(status, want):
    from app.db.base import init_db, session_scope
    from app.db.models import StrategyState
    await init_db()
    async with session_scope() as s:
        if (row := await s.get(StrategyState, G.MAIN)) is not None:
            await s.delete(row)
    async with session_scope() as s:
        if status:
            s.add(StrategyState(key=G.MAIN, name="made up", status=status))
    assert await G.Facts().main_paused() is want


@pytest.mark.asyncio
@pytest.mark.parametrize("status, own", [("pending", True), ("missed", True), ("skipped", False), ("failed", False)])
async def test_a_signal_saved_on_a_day_main_never_began_is_ignored(status, own):
    """The other side's, say, from before the last bars had settled."""
    other = signal(right="C", short_strike=651.0, first_hour_high=652.5)
    got = await make(Facts(status, running=False, signal=other), 11).signal(PLAN, bars)
    assert got.said.decision == GO and got.signal.right == ("P" if own else "C")
    assert ("worked out here" in got.said.reason) is own


@pytest.mark.asyncio
async def test_a_flat_first_hour_is_a_no_and_missing_bars_are_a_wait():
    flat = [{**b, "close": BARS[0]["open"]} for b in BARS]

    async def these(rows):
        async def read():
            return rows
        return (await make(Facts("skipped", signal=None)).signal(PLAN, read)).said
    assert (await these(flat)).decision == NO
    for rows in ([], None, BARS[:30]):
        assert (await these(rows)).decision == WAIT


@pytest.mark.asyncio
async def test_slow_bars_are_read_once_and_never_cancelled(monkeypatch):
    monkeypatch.setattr(G, "LIMIT", 0.3)
    began = []

    async def slow():
        began.append(1)
        await asyncio.sleep(0.5)
        return BARS
    gate, start = make(Facts("skipped", signal=None)), time.monotonic()
    first = await gate.signal(PLAN, slow)
    assert first.said == Said(WAIT, "the first hour's prices are still being read")
    assert time.monotonic() - start < 0.35
    while (got := await gate.signal(PLAN, slow)).said.decision == WAIT:
        assert time.monotonic() - start < 2
    assert got.said.decision == GO and len(began) == 1


# --- the limit for both -------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("limit, facts, qty, want", [
    (2, {}, 1, 1), (2, {}, 3, 1), (1, {}, 1, 0), (0, {}, 1, 0), (10, {"sized_qty": 4}, 3, 3),
    (1, {"status": "skipped"}, 1, 1), (1, {"status": None, "running": False}, 1, 1), (None, {}, 5, 5)])
async def test_the_room_is_what_main_leaves(limit, facts, qty, want):
    f = Facts(**facts)
    f.limit = (True, limit)
    n, why = await make(f, 11).room(PLAN, qty)
    assert n == want and why


@pytest.mark.asyncio
async def test_a_lost_order_of_mains_keeps_its_money_and_its_place():
    """Given up 20 s after it was sent; it may land until the close."""
    s = await mine()

    def after(**data):
        return Facts("skipped", entry_quantity=0, **data)
    lost = [{"ref": "x"}]
    for data, room, power, go in (({"lost": lost}, 1, 200.16, True), ({"lost": lost}, 1, 200.15, False),
                                  ({"late_filled": 1}, 1, 100.08, True), ({"late_filled": 0}, 2, 100.08, True)):
        f = after(**data)
        assert (await make(f).room(PLAN, 5))[0] == room
        f.power = power
        assert (await make(f).may_send(PLAN, s, 1, Own())).decision == (GO if go else WAIT)
    f = after(lost=lost)
    f.limit = (True, 1)
    assert (await make(f).room(PLAN, 1))[0] == 0
    f.power = 102.07                                        # 100.08 for main's order, 2.00 more for its own
    assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == WAIT
    f.power = 102.08
    assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == GO
    assert (await make(f, 0.7).signal(PLAN, no_bars)).said.decision == GO       # no waiting for it


@pytest.mark.asyncio
@pytest.mark.parametrize("held, power, more", [(1, 100.08, 2.0), (0, 200.16, 102.08)])
async def test_a_lost_order_main_holds_after_all_isnt_paid_for_twice(held, power, more):
    """``power`` is enough for a new order, ``more`` for a new price: a cent less isn't."""
    s = await mine()
    f = Facts("open", entry_quantity=held, lost=[{"ref": "x"}])
    assert (await make(f).room(PLAN, 5))[0] == 1                      # it counts once for the limit
    for cents, want in ((0, GO), (0.01, WAIT)):
        f.power = round(power - cents, 2)
        assert (await make(f).may_send(PLAN, s, 1, Own())).decision == want
        f.power = round(more - cents, 2)
        assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == want


@pytest.mark.asyncio
async def test_an_unknown_limit_or_size_is_a_wait():
    f = Facts()
    f.limit = (False, None)
    assert (await make(f).room(PLAN, 1))[0] is None
    assert (await make(Facts(sized_qty=None)).room(PLAN, 1))[0] is None
    f = Facts()
    f.fail["limit"] = RuntimeError("locked")
    assert (await make(f).room(PLAN, 1)) == (None, "the limit for both QQQ spreads can't be read")


# --- may I send ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_first_order_may_go_when_everything_is_read_and_fits():
    f, s = Facts(), await mine()
    assert (await make(f).may_send(PLAN, s, 1, Own())).decision == GO
    assert sorted(f.asked[-3:]) == ["orders", "positions", "power"]
    assert f.asked.index("orders") < f.asked.index("positions")


@pytest.mark.asyncio
async def test_what_stops_an_order():
    s = await mine()

    async def said(f, minutes=2.0, own=Own(), qty=1):
        return await make(f, minutes).may_send(PLAN, s, qty, own)
    assert "goes first" in (await said(Facts("entering", entry_quantity=0), 0.5)).reason
    f = Facts("entering", entry_quantity=0)
    f.power = 200.15                                            # two spreads need 200.16
    assert "not enough" in (await said(f)).reason
    f.power = 200.16
    assert (await said(f)).decision == GO
    f = Facts()
    f.held = {s.short_symbol: {"qty": -1}}
    assert (await said(f)).alert and (await said(f)).decision == WAIT
    assert (await said(f, own=Own(held={s.short_symbol: -1}))).decision == GO
    f = Facts()
    f.orders = [{"id": "x", "status": "new", "legs": [{"symbol": s.long_symbol}]}]
    assert (await said(f)).decision == WAIT
    assert (await said(f, own=Own(order_ids=frozenset({"x"})))).decision == GO


@pytest.mark.asyncio
async def test_alpaca_is_asked_again_only_after_a_rest_and_a_go_is_never_repeated(monkeypatch):
    monkeypatch.setattr(G, "ALPACA_REST", 0.3)
    f, s = Facts(), await mine()
    f.power = 1.0
    gate = make(f)
    for _ in range(5):
        assert (await gate.may_send(PLAN, s, 1, Own())).decision == WAIT
    assert f.asked.count("power") == 1 and f.asked.count("main") == 5
    await asyncio.sleep(0.35)
    f.power = 1e4
    for n in range(2, 5):
        assert (await gate.may_send(PLAN, s, 1, Own())).decision == GO
        assert f.asked.count("power") == n


# --- may I re-price -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_replacement_needs_money_only_while_main_is_entering():
    s = await mine()
    f = Facts()
    f.power = 0.0
    assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == GO and "power" not in f.asked
    f = Facts("entering", entry_quantity=0)
    f.power = 102.07
    assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == WAIT     # 100.08 for main, 2.00 more
    f.power = 102.08
    assert (await make(f).may_replace(PLAN, s, 1, 2.0)).decision == GO


# --- it never raises, and never takes long ------------------------------------------------

def questions(gate, s):
    return {"signal": gate.signal(PLAN, bars), "room": gate.room(PLAN, 1),
            "send": gate.may_send(PLAN, s, 1, Own()), "replace": gate.may_replace(PLAN, s, 1, 2.0)}


def decision(answer) -> str:
    if isinstance(answer, tuple):
        return WAIT if answer[0] is None else GO
    return getattr(answer, "said", answer).decision


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [RuntimeError("no answer"), 9.0], ids=["fails", "hangs"])
@pytest.mark.parametrize("read, waits", [
    ("main", {"signal", "room", "send", "replace"}), ("xsp", {"signal", "send"}), ("limit", {"room"}),
    ("power", {"send", "replace"}), ("orders", {"send"}), ("positions", {"send"})])
async def test_a_failed_or_hanging_read_is_a_wait_in_time(monkeypatch, read, waits, how):
    monkeypatch.setattr(G, "LIMIT", 0.25)
    s = await mine()
    for name in ("signal", "room", "send", "replace"):
        f = Facts("entering", entry_quantity=0)
        f.fail[read] = how
        asked, began = questions(make(f), s), time.monotonic()
        answer = await asked.pop(name)
        for other in asked.values():
            other.close()
        assert time.monotonic() - began < 0.6
        assert (decision(answer) == WAIT) == (name in waits), (name, answer)


@pytest.mark.asyncio
async def test_slow_answers_from_alpaca_still_fit_the_limit(monkeypatch):
    """1.1 s for each of the three, in real time: one after the other they never would."""
    monkeypatch.setattr(G, "LIMIT", 0.3)
    f, s = Facts(), await mine()
    f.fail = {"power": 0.11, "orders": 0.11, "positions": 0.11}
    assert (await make(f).may_send(PLAN, s, 1, Own())).decision == GO


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [RuntimeError("no answer"), 9.0], ids=["fails", "hangs"])
@pytest.mark.parametrize("read", ["power", "orders", "positions", "main"])
async def test_what_cannot_be_read_asks_for_a_person(monkeypatch, read, how):
    """The runner alerts only when it lasts."""
    monkeypatch.setattr(G, "LIMIT", 0.25)
    f, s = Facts(), await mine()
    f.fail[read] = how
    said = await make(f).may_send(PLAN, s, 1, Own())
    assert said.decision == WAIT and said.alert


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"signal": "x"}, {"signal": {"right": "P"}}, {"signal": signal(right="Q")},
                                  {"signal": signal(session_date="2026-11-20")}, {"signal": 7}])
async def test_a_saved_day_it_cannot_read_is_a_wait(data):
    assert (await make(Facts(**data)).signal(PLAN, no_bars)).said.decision == WAIT


# --- the real reads, against a made-up Alpaca -----------------------------------------------

@pytest.mark.asyncio
async def test_the_real_reads_ask_only_with_get(monkeypatch):
    calls = []

    async def request(method, path, *, params=None, **kw):
        calls.append((method, path, (params or {}).get("status")))
        return {"/v2/account": {"options_buying_power": "250.50"}, "/v2/positions": [
            {"symbol": "QQQ261123P00646000", "qty": "1", "side": "short"}],
            "/v2/orders": [{"id": "o1", "status": "new", "legs": []}]}[path]
    monkeypatch.setattr(alpaca_client, "request", request)
    monkeypatch.setattr(ledger, "request", request)
    f = G.Facts()
    assert await f.buying_power() == 250.5
    assert [o["id"] for o in await f.open_orders()] == ["o1"]
    assert (await f.positions())["QQQ261123P00646000"]["qty"] == -1
    assert calls == [("GET", "/v2/account", None), ("GET", "/v2/orders", "open"), ("GET", "/v2/positions", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, {}, [{"id": "x"}] * 500])
async def test_an_empty_reply_is_not_an_empty_account(monkeypatch, reply):
    async def request(*_a, **_kw):
        return reply
    monkeypatch.setattr(alpaca_client, "request", request)
    for read in (G.Facts().open_orders, G.Facts().positions):
        with pytest.raises(ValueError):
            await read()


@pytest.mark.asyncio
@pytest.mark.parametrize("live, rows, want", [
    (True, None, (False, None)), (True, {}, (True, 1)), (True, {"qqq_credit_spread": 3}, (True, 3)),
    (True, {"qqq_credit_spread": 3, QQQ_BOTH: 2}, (True, 2)), (True, {QQQ_BOTH: 0}, (True, 0)),
    (False, {QQQ_BOTH: 1}, (True, None))])
async def test_the_limit_for_both_follows_main_until_it_is_saved(monkeypatch, live, rows, want):
    async def refresh():
        return rows
    monkeypatch.setattr(strategy_caps, "refresh", refresh)
    monkeypatch.setattr(account_mode, "is_live", lambda: live)
    monkeypatch.setattr(account_mode, "env_cap", lambda _key: None)
    monkeypatch.setattr(qqq_keys, "QQQ_MOST", None)
    assert await G.Facts().both_limit() == want
    monkeypatch.undo()
    monkeypatch.setattr(strategy_caps, "refresh", refresh)
    monkeypatch.setattr(account_mode, "is_live", lambda: live)
    monkeypatch.setattr(account_mode, "env_cap", lambda _key: None)
    most = 3 if QQQ_BOTH in (rows or {}) else 2             # main's two and range-edge's one
    known, limit = await G.Facts().both_limit()
    assert known == want[0] and limit == (want[1] if want[1] is None else min(want[1], most))


def test_its_source_sends_and_saves_nothing():
    code = re.sub(r'"""[\s\S]*?"""', "", Path(G.__file__).read_text())
    assert not re.search(r"POST|DELETE|PATCH|submit|cancel_|write|commit|\bs\.add\(|delete\(|update_session|create_session", code)
