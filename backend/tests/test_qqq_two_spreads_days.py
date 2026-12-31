"""Whole days with two spreads for main and one for range-edge, while only one of main's two has filled. The
app saves that part only when the entry ends, so range-edge must go on counting main in full until then."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from tests import qqq_two_day as T
from tests.qqq_alpaca_day import _CLOSING

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
SIZE = {"main": 2, "edge": 1}


class Day:
    """Main sells one of two at once and the other rests. ``cash``: Alpaca's buying power at the start."""

    def __init__(self, day, cash, limit):
        self.day, self.al, self.gone, self.sent = day, day.alpaca, set(), []
        self.al.power = lambda: cash - 100 * sum(self.held(w) + self.working(w) for w in SIZE)
        day.facts.limit, real = (True, limit), self.al._answer

        def answer(req):
            if T._who.get() in self.gone:
                raise httpx.ConnectError("the process is gone", request=req)
            if req.method == "POST" and T.EDGE in req.content.decode():
                self.sent.append((self.held("main"), self.working("main"), self.al.power()))
            return real(req)
        self.al._answer = answer
        for w, make in list(day.runners.items()):
            def sized(make=make, w=w):
                r = make()
                r.p = replace(r.p, max_contracts=SIZE[w])
                return r
            day.runners[w] = sized

    def held(self, w):
        return sum(int(o["filled_qty"]) for o in self.al.ours(w))

    def working(self, w):
        return sum(int(o["qty"]) - int(o["filled_qty"]) for o in self.al.ours(w) if o["status"] not in _CLOSING)

    def second_fills(self):
        for o in self.al.ours("main"):
            if o["status"] not in _CLOSING:
                net = abs(float(o["limit_price"]))
                self.al.fill(o["id"], 1, dict(zip(T.LEGS[T.MAIN], (0.40 + net, 0.40))))

    async def killed(self):
        """Both workers end at once and can't do anything on the way out: main's order stays at Alpaca."""
        self.gone = {"main", "edge"}
        for w in ("main", "edge"):
            task = self.day.clock.tasks.pop(w)
            self.day.facts.running.discard(w)
            while not task.done():
                task.cancel()
                await T._real_sleep(0)
            await asyncio.gather(task, return_exceptions=True)
            self.day.clock.waiting.pop(w, None)
        self.gone = set()


async def begin(monkeypatch, tmp_path, cash, limit, last="10:40"):
    d = Day(await T.two_day(monkeypatch, tmp_path, main=(1, "rest"), last_entry=last), cash, limit)
    d.day.start()
    await d.day.until(10, 35)
    main = await d.day.row("main")
    assert (main["status"], main["data"].get("entry_quantity"), d.held("main"), d.working("main")) == ("entering", None, 1, 1)
    return d


@pytest.mark.parametrize("cash, limit, edge, why", [
    (10_000, 3, "open", ""), (505, 3, "open", ""),                  # enough for main's two and its own
    (405, 3, "skipped", "$200.16 of it for the main spread"),       # one of main's is paid for: still kept free
    (10_000, 2, "skipped", "the main spread uses 2")])
async def test_while_one_of_two_has_filled_main_counts_in_full(monkeypatch, tmp_path, cash, limit, edge, why):
    d = await begin(monkeypatch, tmp_path, cash, limit)
    try:
        await d.day.until(10, 42)
        main, e = await d.day.row("main"), await d.day.row("edge")
        assert (main["status"], main["data"]["open_qty"], d.held("main"), d.working("main")) == ("open", 1, 1, 0)
        assert e["status"] == edge and why in e["reason"] and d.held("edge") == (edge == "open")
        assert d.held("main") + d.held("edge") <= limit
    finally:
        await d.day.stop()


async def test_when_the_second_fills_range_edge_goes_with_what_is_left(monkeypatch, tmp_path):
    d = await begin(monkeypatch, tmp_path, 305, 3)
    try:
        assert d.sent == []
        d.second_fills()
        await d.day.until(10, 42)
        assert await d.day.status() == {"main": "open", "edge": "open"} and d.sent == [(2, 0, 105)]
        assert (await d.day.row("main"))["data"]["open_qty"] == 2
    finally:
        await d.day.stop()


@pytest.mark.parametrize("while_down", ["nothing", "the second fills"])
async def test_after_a_crash_in_between_it_waits_until_main_knows_what_it_holds(monkeypatch, tmp_path, while_down):
    d = await begin(monkeypatch, tmp_path, 305, 3, last="10:50")
    try:
        await d.killed()
        await d.day.until(10, 36)
        if while_down != "nothing":
            d.second_fills()
        await d.day.until(10, 38)
        d.day.start()
        await d.day.until(10, 52)
        held = 1 if while_down == "nothing" else 2                   # the rest isn't tried again after a crash
        main = await d.day.row("main")
        assert (main["status"], main["data"]["open_qty"], d.held("main"), d.working("main")) == ("open", held, held, 0)
        assert d.sent == [(held, 0, 305 - 100 * held)] and d.held("edge") == 1
    finally:
        await d.day.stop()
