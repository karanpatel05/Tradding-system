"""Range-edge loses Alpaca's reply to its entry order (see test_qqq_lost_order.py for main): every
way its entry can end gives the order up the same way, no second one ever goes out, and main
notices nothing of it. All prices are made up."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.strategies.qqq_credit_spread import runner as runner_mod
from app.strategies.qqq_range_edge.strategy import QqqRangeEdgeStrategy
from tests.qqq_two_day import EDGE, MAIN, WHO
from tests.test_qqq_entry_gate import (GO, LOST, NAME, NO, WAIT, Refuses, a_day, after, clean_db,  # noqa: F401
                                       row, run_until)
from tests.test_qqq_spread_runner import PLAN
from tests.test_qqq_two_days import both  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("armed")


# --- the runner with a scripted gate: each way out ------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["the gate says no", "too late while it waits", "too late: no price",
                                  "paused while it waits", "paused as the gate says go"])
async def test_every_way_out_gives_a_lost_order_up(ends):
    broker, paused = Refuses(LOST, landed=False), []
    second = {"the gate says no": NO("the contract is held"), "paused as the gate says go": GO(),
              "too late: no price": GO()}.get(ends, WAIT("no money"))
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), second)])
    if "late" in ends:
        r._entry_deadline = lambda plan: plan.entry + timedelta(minutes=2)
    if ends == "too late: no price":
        read = feed.option_quotes

        async def none(occs, expiry, max_age=30):
            return {} if broker.sent_at else await read(occs, expiry, max_age)
        feed.option_quotes = none
        submit = broker.submit_spread

        async def slow(*a, **k):                 # the price is old when the reply is given up
            out = await submit(*a, **k)
            await clock.sleep(10)
            return out
        broker.submit_spread = slow
    if ends == "paused while it waits":
        async def is_paused():
            return bool(broker.sent_at) and clock.now() >= broker.sent_at[0] + timedelta(seconds=5)
        r.entries_paused_fn = is_paused
    if ends == "paused as the gate says go":
        asked = r.gate.may_send

        async def may_send(*a):
            if broker.sent_at:
                paused.append(1)
            return await asked(*a)
        r.gate.may_send = may_send

        async def is_paused():
            return bool(paused)
        r.entries_paused_fn = is_paused
    given_up, give_up = [], r._give_up

    def noted(*a):
        given_up.append(clock.now())
        give_up(*a)
    r._give_up = noted
    await run_until(r, clock, after(minutes=3))
    s = await row()
    assert s["status"] == "skipped" and len(broker.sent_at) == 1, s["reason"]
    assert [m["ref"] for m in s["data"]["lost"]] == ["R7"] and not s["data"]["unsettled"]
    assert len(given_up) == 1 and given_up[0] >= broker.sent_at[0] + timedelta(seconds=runner_mod.LANDS_WITHIN)
    await run_until(r, clock, PLAN.close + timedelta(minutes=6))
    assert len(broker.sent_at) == 1 and [m["ref"] for m in (await row())["data"]["lost"]] == ["R7"]


@pytest.mark.asyncio
async def test_an_id_that_was_saved_but_never_sent_is_not_looked_for():
    """The save took so long that the gate was asked again, and it said no."""
    broker = Refuses()
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=2), NO("held"))])
    refs, track = [], r._track

    async def new_ref(opening, qty):
        refs.append("R1")
        return "R1"

    async def slow(sess, m):
        await track(sess, m)
        if m.get("state") == "sending":
            await clock.sleep(4)
    broker.new_ref, r._track = new_ref, slow
    await run_until(r, clock, after(minutes=3))
    s = await row()
    assert refs == ["R1"] and broker.sent_at == [] and s["status"] == "skipped"
    assert "lost" not in s["data"] and not s["data"]["unsettled"] and broker.looked_up == []


@pytest.mark.asyncio
async def test_an_order_found_while_it_waits_is_told_once():
    r, clock, feed, broker = a_day(broker=Refuses(LOST, landed=True),
                                   may_send=[(PLAN.open, GO()), (after(seconds=1), WAIT("no money"))])
    await run_until(r, clock, after(minutes=2))
    assert (await row())["status"] == "open"
    [told] = [a for a in r.alerts if "the order arrived" in a]
    assert told.startswith(NAME)


# --- both strategies, the real gate ------------------------------------------------------------------------
class Lose:
    """The first order of ``who`` gets no reply; ``land()`` puts it at Alpaca."""

    def __init__(self, day, who="edge"):
        self.day, self.who, self.req, self.sent, self.ids = day, who, None, [], set()
        self.post = day.alpaca._post
        day.alpaca._post = self._answer

    def _answer(self, req):
        if WHO[self.who] not in json.loads(req.content)["client_order_id"]:
            return self.post(req)
        self.sent.append(self.day.clock.now())
        self.ids.add(json.loads(req.content)["client_order_id"])
        self.req = self.req or req
        return httpx.Response(504, json={"message": "gateway timeout"})

    async def until_lost(self):
        end = self.day.clock.now() + timedelta(minutes=20)
        while not self.sent:
            assert self.day.clock.now() < end, f"{self.who} never sent an order that could be lost"
            await self.day.clock.until(self.day.clock.now() + timedelta(seconds=0.25))

    def land(self):
        assert self.post(self.req).status_code == 200


def said(day, text):
    return [a for a in day.alerts if text in a]


async def gives_up(day, who="edge", lose=None):
    """``who`` loses its reply and is paused; its day is over before the order lands."""
    lose = lose or Lose(day, who)
    await lose.until_lost()
    day.paused.add(who)
    await day.clock.until(lose.sent[-1] + timedelta(seconds=40))
    s = await day.row(who)
    assert s["status"] == "skipped" and len(s["data"]["lost"]) == 1 and day.alpaca.ours(who) == []
    return lose


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [45, 7200])
@pytest.mark.parametrize("restart", [False, True])
async def test_after_it_was_given_up_no_second_order_goes_out(both, late, restart):  # noqa: F811
    """It lands after the 20 s: nobody works with it any more, Pause's answer says it may still fill."""
    seen = {}

    async def script(day, with_edge):
        day.start()
        if with_edge:
            lose = await gives_up(day)
            seen["state"] = await QqqRangeEdgeStrategy().entry_state()
            if restart:
                await day.stop("edge")
            await day.clock.until(lose.sent[0] + timedelta(seconds=late))
            lose.land()
            if restart:
                day.paused.discard("edge")
                day.start("edge")
            seen["sent"] = len(lose.sent)
        await day.until(16, 7)
    day = await both(script, edge=("fill",))
    [order] = day.alpaca.ours("edge")
    s, main = await day.row("edge"), await day.row("main")
    assert s["status"] == "skipped" and seen["sent"] == 1 and s["data"]["lost"] == [{"ref": s["data"]["lost"][0]["ref"]}]
    assert seen["state"]["order"] == "may_fill" and seen["state"]["lost"] is True
    assert len(said(day, "QQQ edge entry: Alpaca never confirmed")) == 1           # not again after the restart
    assert main["status"] == "expiry_pending" and main["data"]["open_qty"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
async def test_for_each_strategy_an_order_that_lands_12_s_late_is_found_and_stays_the_only_one(  # noqa: F811
        monkeypatch, tmp_path, who):
    """What ``runner.LOST_ORDERS_FOR`` promises for each key in it."""
    from tests.qqq_two_day import two_day
    assert WHO[who] in runner_mod.LOST_ORDERS_FOR
    day = await two_day(monkeypatch, tmp_path)
    try:
        day.start()
        lose = Lose(day, who)
        await lose.until_lost()
        day.paused.add(who)                          # so nothing is sent again meanwhile
        await day.clock.until(lose.sent[0] + timedelta(seconds=12))
        lose.land()
        await day.until(10, 45)
        [order] = day.alpaca.ours(who)
        s = await day.row(who)
        assert len(lose.sent) == 1 and order["status"] == "filled"
        assert s["status"] == "open" and s["data"]["open_qty"] == 1 and "lost" not in s["data"]
        assert len(said(day, "the order arrived")) == 1
    finally:
        await day.stop()


def test_the_line_names_exactly_the_two_qqq_strategies():
    """As it stands in the file, where range-edge's switch reads it."""
    lines = [x for x in Path(runner_mod.__file__).read_text().splitlines() if x.startswith("LOST_ORDERS_FOR")]
    assert lines == [f'LOST_ORDERS_FOR = ("{MAIN}", "{EDGE}")']


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
async def test_a_strategy_the_line_does_not_name_sends_no_entry_and_says_so(monkeypatch, tmp_path, who):
    from tests.qqq_two_day import two_day
    monkeypatch.setattr(runner_mod, "LOST_ORDERS_FOR", tuple(k for k in WHO.values() if k != WHO[who]))
    day = await two_day(monkeypatch, tmp_path)
    try:
        day.start()
        await day.until(10, 45)
        other = "edge" if who == "main" else "main"
        assert day.alpaca.ours(who) == [] and len(day.alpaca.ours(other)) == 1
        s = await day.row(who)
        assert s["status"] == "skipped" and "Alpaca's reply is lost" in s["reason"]
        [told] = said(day, "no order today")
        assert told.startswith("QQQ edge") is (who == "edge")
    finally:
        await day.stop()


@pytest.mark.asyncio
async def test_a_close_never_asks_the_line(monkeypatch):
    r, clock, feed, broker = a_day()
    await run_until(r, clock, after(minutes=11))
    assert (await row())["status"] == "open" and len(broker.submits) == 1
    monkeypatch.setattr(runner_mod, "LOST_ORDERS_FOR", ())
    await r.do_final_close(PLAN, await row())
    assert len(broker.submits) > 1 and not broker.submits[-1]["opening"]


@pytest.mark.asyncio
async def test_each_gives_up_only_its_own_lost_order(monkeypatch, tmp_path):
    from tests.qqq_two_day import two_day
    day = await two_day(monkeypatch, tmp_path)
    try:
        day.start()
        edges = Lose(day, "edge")                    # it enters while main's 20 s are just over
        first = await gives_up(day, "main")
        second = await gives_up(day, "edge", edges)
        await day.until(16, 7)
        assert len(first.ids) == len(second.ids) == 1            # sent again only as the same order
        lost = {who: [m["ref"] for m in (await day.row(who))["data"]["lost"]] for who in ("main", "edge")}
        told = said(day, "never confirmed")
        assert [("QQQ edge" in a, ref in a) for a, ref in zip(told, (lost["main"][0], lost["edge"][0]))] == [
            (False, True), (True, True)] and len(told) == 2
        assert MAIN in lost["main"][0] and EDGE in lost["edge"][0] and [len(x) for x in lost.values()] == [1, 1]
    finally:
        await day.stop()
