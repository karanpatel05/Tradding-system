"""Range-edge's real gate inside the real QQQ runner, over a made-up day. Main isn't run here: its
saved day is written by the test. The account is the runner's own made-up broker."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_range_edge import gate as G
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed, day_bars,
                                          make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)
from tests.test_range_edge_gate import BARS, MAINS

SHORT, LONG = "QQQ261123P00648000", "QQQ261123P00647000"     # two below main's 650


class World(G.Facts):
    """Main's day as the test says, and the account as the made-up broker has it."""

    def __init__(self, clock, broker) -> None:
        self.clock, self.broker = clock, broker
        self.main = lambda now: ("open", {"signal": MAINS.to_dict(), "sized_qty": 1, "entry_quantity": 1})
        self.running, self.xsp, self.power, self.limit = True, None, 10_000.0, (True, 2)
        self.others: list[dict] = []

    async def main_day(self, day):
        got = self.main(self.clock.now())
        return got and {"status": got[0], "data": got[1]}

    def main_running(self):
        return self.running

    async def main_paused(self):
        return False

    async def xsp_status(self, day):
        return self.xsp

    async def buying_power(self):
        return self.power(self.clock.now()) if callable(self.power) else self.power

    async def open_orders(self):
        return [*self.others, *({"id": o["id"], "status": o["status"], "legs": [
            {"symbol": o["s"]}, {"symbol": o["l"]}]} for o in self.broker.orders.values())]

    async def positions(self):
        return {s: {"qty": q} for s, q in self.broker.net.items() if q}

    async def both_limit(self):
        return self.limit


def a_day():
    clock = FakeClock(PLAN.open + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    feed.quotes = {SHORT: {"bid": .24, "ask": .28, "mid": .26}, LONG: {"bid": .10, "ask": .12, "mid": .11}}
    broker = FakeBroker(feed)
    broker.net = {SHORT: 0, LONG: 0}
    r = make(clock, feed, broker)
    world = World(clock, broker)
    r.gate, r.name = G.RangeEdgeGate(clock, world), "QQQ range-edge"
    r._cap_key = "qqq_credit_spread"
    broker.at = []
    broker.on_submit = lambda _n: broker.at.append(clock.now())
    return r, clock, broker, world


async def ends(r, clock, minutes=12):
    await run_until(r, clock, PLAN.entry + timedelta(minutes=minutes))
    return await store.get_session(KEY, DAY)


def entering(until):
    """Main works its order until then."""
    def day(now):
        data = {"signal": MAINS.to_dict(), "sized_qty": 1}
        return ("entering", data) if now < until else ("open", {**data, "entry_quantity": 1})
    return day


@pytest.mark.asyncio
async def test_it_enters_its_own_strikes_once_main_is_done():
    r, clock, broker, _ = a_day()
    row = await ends(r, clock)
    assert row["status"] == "open" and broker.net == {SHORT: -1, LONG: 1}
    assert (row["data"]["signal"]["short_strike"], row["data"]["moved_by"]) == (648.0, 0)
    assert len(broker.submits) == 1


@pytest.mark.asyncio
async def test_it_lets_main_go_first_until_1031_and_then_needs_the_money_for_both():
    r, clock, broker, world = a_day()
    world.main = entering(PLAN.entry + timedelta(minutes=5))
    row = await ends(r, clock)
    assert row["status"] == "open" and broker.at[0] >= PLAN.entry + timedelta(minutes=1)
    assert broker.at[0] < PLAN.entry + timedelta(minutes=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["money", "order", "xsp"])
async def test_it_waits_for_what_is_missing_and_then_enters(monkeypatch, what):
    monkeypatch.setattr(G, "ALPACA_REST", 0.0)              # that rest runs on the real clock
    r, clock, broker, world = a_day()
    free = PLAN.entry + timedelta(minutes=4)
    if what == "money":
        world.power = lambda now: 100.07 if now < free else 100.08
    elif what == "xsp":
        world.xsp = "entering"
    else:
        world.others = [{"id": "x", "status": "new", "legs": [{"symbol": LONG}]}]

    async def later():
        await run_until(r, clock, PLAN.entry + timedelta(minutes=12))
    sleep = clock.sleep

    async def step(seconds):
        await sleep(seconds)
        if clock.now() >= free:
            world.xsp, world.others = None, []
    clock.sleep = step
    await later()
    row = await store.get_session(KEY, DAY)
    assert row["status"] == "open" and broker.at[0] >= free, row["reason"]


@pytest.mark.asyncio
async def test_no_room_ends_the_day_without_an_order_or_an_alert():
    r, clock, broker, world = a_day()
    world.limit = (True, 1)
    row = await ends(r, clock)
    assert row["status"] == "skipped" and "limit for both" in row["reason"]
    assert broker.submits == [] and r.alerts == []


@pytest.mark.asyncio
async def test_main_off_for_the_day_its_own_rule_picks_the_strikes():
    r, clock, broker, world = a_day()
    world.main, world.running = lambda now: None, False
    row = await ends(r, clock, 15)
    assert row["status"] == "open" and row["data"]["signal"]["short_strike"] == 648.0
    assert broker.at[0] > PLAN.entry + timedelta(minutes=10)    # main could still have begun
    assert L.first_hour_signal(BARS, PLAN)[0].short_strike == 650.0


@pytest.mark.asyncio
async def test_a_wait_until_the_last_entry_time_ends_with_its_reason_and_one_alert():
    r, clock, broker, world = a_day()
    clock.t = PLAN.entry - timedelta(minutes=1)
    world.xsp = "entering"
    row = await ends(r, clock, 275)
    assert row["status"] == "skipped" and "No entry today" in row["reason"] and "XSP" in row["reason"]
    assert broker.submits == [] and len(r.alerts) == 1
