"""An entry order whose reply is lost and that lands only after the 20 s, when it was given up. Here
with the real gate and prices: every way range-edge's entry can end; and what main's lost order leaves
range-edge of the money and of the limit for both. More cases: test_qqq_two_days_lost_order.py; main's own: test_qqq_lost_order.py. Prices are made up."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from tests.qqq_two_day import E_LONG, E_SHORT, WHO, two_day
from tests.test_qqq_spread_runner import LONG, SHORT

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]

# How range-edge's entry can end while its order is still missing: each way has its own exit.
ENDS = ("paused while the gate waits", "paused while the gate says go", "the gate waits to the end",
        "no price to the end")


class Lost:
    """The first request of ``who`` gets no reply; the order lands when ``land`` is called."""

    def __init__(self, m, day, *who):
        self.day, self.reqs, self.at, self.post = day, {}, {}, type(day.alpaca)._post
        self.who = {WHO[w]: w for w in who}
        m.setattr(day.alpaca, "_post", self.lose)

    def lose(self, req):
        name = json.loads(req.content)["client_order_id"]
        w = next((w for key, w in self.who.items() if key in name), None)
        if w is None or w in self.reqs and json.loads(self.reqs[w].content)["client_order_id"] != name:
            return self.post(self.day.alpaca, req)
        self.reqs.setdefault(w, req)
        self.at.setdefault(w, self.day.clock.now())
        raise httpx.ReadTimeout("the reply never came", request=req)

    def land(self, w):
        assert self.post(self.day.alpaca, self.reqs[w]).status_code == 200


async def when(day, done, step=0.5, limit=timedelta(minutes=20)):
    end = day.clock.now() + limit
    while not (await done()):
        assert day.clock.now() < end, "it never happened"
        await day.clock.until(day.clock.now() + timedelta(seconds=step))


async def given_up(day, w):
    async def done():
        return ((await day.row(w) or {}).get("data") or {}).get("lost")
    await when(day, done)
    s = await day.row(w)
    assert s["status"] == "skipped" and not s["data"].get("unsettled") and not day.alpaca.ours(w)


async def ends(m, day, lost, how):
    """Range-edge's order is lost, and its entry ends in this way."""
    power = day.facts.buying_power

    async def unread():
        if "edge" in lost.reqs and "gate waits" in how:
            raise OSError("Alpaca can't be read")
        return await power()
    m.setattr(day.facts, "buying_power", unread)
    day.start()

    async def is_lost():
        return "edge" in lost.reqs
    await when(day, is_lost, step=0.25)
    if how.startswith("paused"):
        day.paused.add("edge")
    if how == "no price to the end":
        day.feeds["edge"].quotes = {}
    await given_up(day, "edge")


def opening(how):
    return {} if how.startswith("paused") else {"last_entry": "10:35"}


def given_up_alerts(day):
    return [a for a in day.alerts if "never confirmed" in a]


async def close_of_day(day):
    for f in day.feeds.values():
        f.spot_price = 652.0
    await day.until(16, 20)
    assert day.alpaca.problems == []


# --- range-edge's order lands late -------------------------------------------------------------------
@pytest.mark.parametrize("how", ENDS)
async def test_every_way_its_entry_can_end_leaves_one_order_at_most(monkeypatch, tmp_path, how):
    day = await two_day(monkeypatch, tmp_path, edge=("rest",), **opening(how))
    try:
        await ends(monkeypatch, day, lost := Lost(monkeypatch, day, "edge"), how)
        gave_up = day.clock.now()
        assert (gave_up - lost.at["edge"]).total_seconds() >= 20
        await day.clock.until(gave_up + timedelta(seconds=45))
        lost.land("edge")
        await close_of_day(day)
        assert len(day.alpaca.ours("edge")) == len(day.alpaca.ours("main")) == 1
        s = await day.row("edge")
        assert s["status"] == "skipped" and len(s["data"]["lost"]) == 1 and not s["data"].get("open_qty")
        told, = given_up_alerts(day)
        assert told.startswith("QQQ edge entry: Alpaca never confirmed") and "cancel the order" in told
        assert s["data"]["lost"][0]["ref"] in told and "1 spread(s) at most" in told
        assert E_SHORT in told and E_LONG in told and SHORT not in told and LONG not in told
        assert not any("No spread was opened" in a for a in day.alerts)
    finally:
        await day.stop()


# --- main's order lands late: its money and its place in the limit for both ---------------------------------
async def main_gives_up(day, lost):
    """Main loses its order, is paused and gives it up; range-edge isn't started yet."""
    day.start("main")

    async def is_lost():
        return "main" in lost.reqs
    await when(day, is_lost, step=0.25)
    day.paused.add("main")
    await given_up(day, "main")


@pytest.mark.parametrize("lands", ["never", "before range-edge", "after range-edge"])
@pytest.mark.parametrize("limit, enters", [(1, False), (2, True)])
async def test_mains_lost_order_keeps_its_place_in_the_limit(monkeypatch, tmp_path, lands, limit, enters):
    day = await two_day(monkeypatch, tmp_path)
    day.facts.limit = (True, limit)
    lost = Lost(monkeypatch, day, "main")
    try:
        await main_gives_up(day, lost)
        if lands == "before range-edge":
            lost.land("main")
        day.start("edge")
        await day.until(10, 45)
        s = await day.row("edge")
        assert s["status"] == ("open" if enters else "skipped"), s["reason"]
        assert enters or "the main spread uses 1" in s["reason"]
        if lands == "after range-edge":
            lost.land("main")
        await close_of_day(day)
        held = sum(o["status"] == "filled" for w in ("main", "edge") for o in day.alpaca.ours(w))
        assert held <= limit
        told, = given_up_alerts(day)
        assert told.startswith("QQQ entry: Alpaca never confirmed") and SHORT in told and LONG in told
    finally:
        await day.stop()


@pytest.mark.parametrize("power, enters", [(150.0, False), (300.0, True)])
async def test_its_money_is_kept(monkeypatch, tmp_path, power, enters):
    day = await two_day(monkeypatch, tmp_path)
    day.alpaca.power = lambda: power
    lost = Lost(monkeypatch, day, "main")
    try:
        await main_gives_up(day, lost)
        day.start("edge")
        await day.until(10, 45)
        assert (len(day.alpaca.ours("edge")) == 1) is enters
    finally:
        await day.stop()


@pytest.mark.parametrize("cash", [205, 305])
async def test_a_lost_order_of_mains_that_lands_after_the_last_look_isnt_paid_for_twice(monkeypatch, tmp_path, cash):
    """Main holds it and names it as lost. Its money has left the account: the rest is enough for range-edge."""
    day = await two_day(monkeypatch, tmp_path, last_entry="10:45")
    al = day.alpaca
    al.power = lambda: cash - 100 * sum(o["status"] == "filled" for o in al.orders.values())
    lost, answer = Lost(monkeypatch, day, "main"), al._answer

    def lands_after(req):
        out = answer(req)
        if (out.status_code == 404 and WHO["main"] in str(req.url) and not al.ours("main")
                and day.clock.now() - lost.at["main"] >= timedelta(seconds=20)):
            lost.land("main")
        return out
    monkeypatch.setattr(al, "_answer", lands_after)
    try:
        day.start("main")

        async def is_lost():
            return "main" in lost.reqs
        await when(day, is_lost, step=0.25)
        day.paused.add("main")
        day.start("edge")
        await day.until(10, 50)
        main, edge = await day.row("main"), await day.row("edge")
        assert main["status"] == "open" and main["data"]["entry_quantity"] == 1 and len(main["data"]["lost"]) == 1
        assert edge["status"] == "open", edge["reason"]
        assert len(al.ours("main")) == len(al.ours("edge")) == 1
    finally:
        await day.stop()
