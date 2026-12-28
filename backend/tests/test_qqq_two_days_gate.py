"""The day with both QQQ spreads (``qqq_two_day``), seen from range-edge's gate: what its reads
can miss, and what it waits for. Main's requests must stay the same in every case."""
from __future__ import annotations

from datetime import timedelta

import pytest

from tests.qqq_two_day import E_LONG, E_SHORT
from tests.test_qqq_spread_runner import LONG, PLAN, SHORT
from tests.test_qqq_two_days import _utc, both, entered  # noqa: F401  (both: a fixture)

pytestmark = pytest.mark.usefixtures("armed")


def at(day) -> timedelta:
    return day.clock.now() - PLAN.entry


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["main_day", "buying_power", "open_orders", "positions"])
async def test_main_reprices_between_the_gates_read_and_range_edges_order(both, read):  # noqa: F811
    """The answer is old by then: main has cancelled its order and sent one at a lower credit."""
    seen = {}

    async def script(day, with_edge):
        real = getattr(day.facts, read)

        async def late(*a):
            got = await real(*a)
            if at(day) >= timedelta(minutes=1) and "before" not in seen:
                seen["before"] = [o["id"] for o in day.alpaca.ours("main")]
                await day.clock.sleep(20.0)                 # main goes on meanwhile
                seen["after"] = [o["id"] for o in day.alpaca.ours("main")]
            return got
        setattr(day.facts, read, late)
        day.start()
        await day.until(10, 31, 3)                         # while range-edge reads
        day.feeds["main"].quotes[SHORT] = {"bid": 0.74, "ask": 0.78, "mid": 0.76, "bid_size": 40, "ask_size": 25}
        await day.until(10, 40)
        for o in day.alpaca.ours("main"):
            if o["status"] == "new":
                day.alpaca.fill(o["id"], 1, {SHORT: 0.66, LONG: 0.40})
        await day.until(10, 45)
    day = await both(script, main=("rest",) * 9)
    assert len(seen["after"]) > len(seen["before"])         # it did happen
    assert await day.status() == {"main": "open", "edge": "open"}
    assert len(entered(day, "edge")) == 1


@pytest.mark.asyncio
async def test_main_paused_seconds_after_half_past_ten(both):  # noqa: F811
    """Before it has begun to wait or sent anything: its day stays "pending". Range-edge enters
    once main can't start any more, not never."""
    async def script(day, _both):
        day.start()
        await day.until(10, 30, 5)
        row = await day.row("main")
        assert row["status"] == "pending" and not row["data"].get("entry_waiting")
        day.paused.add("main")
        await day.stop("main")
        await day.until(10, 45)
    day = await both(script)
    assert await day.status() == {"main": "pending", "edge": "open"} and day.alpaca.ours("main") == []
    assert _utc("10:40") <= entered(day, "edge")[0][:5] <= _utc("10:41")


@pytest.mark.asyncio
async def test_the_xsp_fly_goes_first(both):  # noqa: F811
    async def script(day, _both):
        async def xsp_status(_day):
            return "entering" if at(day) < timedelta(minutes=6) else "open"
        day.facts.xsp_status = xsp_status
        day.start()
        await day.until(10, 45)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"} and entered(day, "edge")[0][:5] == _utc("10:36")


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["order", "position"])
async def test_somebody_elses_trade_on_its_contracts(both, what):  # noqa: F811
    """By hand at Alpaca, say. It waits, alerts once, and enters when that is gone."""
    async def script(day, _both):
        orders, positions = day.facts.open_orders, day.facts.positions

        def there():
            return at(day) < timedelta(minutes=5)

        async def open_orders():
            by_hand = {"id": "by-hand", "status": "new", "legs": [{"symbol": E_LONG}]}
            return [*await orders(), *([by_hand] if what == "order" and there() else [])]

        async def held():
            return {**await positions(), **({E_SHORT: {"qty": -1}} if what == "position" and there() else {})}
        day.facts.open_orders, day.facts.positions = open_orders, held
        day.start()
        await day.until(10, 45)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"} and entered(day, "edge")[0][:5] == _utc("10:35")
    assert len(day.alerts) == 1 and "QQQ261123P0064" in day.alerts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["buying_power", "open_orders", "positions"])
@pytest.mark.parametrize("minutes, alerts", [(0.1, 0), (4, 1)])
async def test_an_account_that_cannot_be_read(both, read, minutes, alerts):  # noqa: F811
    """A moment is nobody's business; minutes are, once."""
    async def script(day, _both):
        real, down = getattr(day.facts, read), []

        async def failing():
            if not down:
                down.append(at(day))
            if at(day) < down[0] + timedelta(minutes=minutes):
                raise OSError("no answer from Alpaca")
            return await real()
        setattr(day.facts, read, failing)
        day.start()
        await day.until(10, 45)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"} and len(day.alerts) == alerts, day.alerts


@pytest.mark.asyncio
async def test_a_corrected_bar_moves_mains_strike_after_a_restart(both):  # noqa: F811
    """Main first works out the 651 put, waits for its prices, and is restarted with the last bar
    corrected: it sells the 650. Range-edge has only ever gone by the strike main really sent."""
    async def script(day, _both):
        day.start()                                         # nothing has run yet
        bars = day.feeds["main"].bars                       # both strategies read these
        right = dict(bars[59])
        bars[59].update(close=651.2, high=651.3)
        await day.until(10, 33)
        assert (await day.row("main"))["status"] == "pending" and day.alpaca.orders == {}
        bars[59].update(right)
        await day.stop("main")
        await day.until(10, 34)
        day.start("main")
        await day.until(10, 45)
    day = await both(script)
    main, edge = (await day.row("main"))["data"]["signal"], (await day.row("edge"))["data"]["signal"]
    assert (main["short_strike"], edge["short_strike"]) == (650.0, 648.0)
    assert await day.status() == {"main": "open", "edge": "open"}
