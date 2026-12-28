"""An entry request leaves only at a price that has just been read, and never after the last entry
time, however long Pause, a price or a save kept it waiting (runner._send, PRICE_OLD).
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from app.engine.manager import engine_manager
from tests.qqq_alpaca_day import KEY, LONG, SHORT
from tests.test_pause_stops_entry import _begin, _entries, _finish, _to
from tests.test_qqq_alpaca_recordings import _never_hangs  # noqa: F401
from tests.test_qqq_lost_order import _said

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]

NEW = {SHORT: {"bid": 1.30, "ask": 1.34, "mid": 1.32, "bid_size": 40, "ask_size": 25},
       LONG: {"bid": 0.60, "ask": 0.62, "mid": 0.61, "bid_size": 60, "ask_size": 12}}
OLD_CREDIT, NEW_CREDIT = 0.33, 0.68              # natural (the first try asks a cent more)


class Prices:
    """The quotes: ``gone`` for a while, slow, or moved to NEW. All in made-up time."""

    def __init__(self, m, day):
        self.day, self.until, self.takes, self.moved, self.reads = day, None, 0.0, False, []
        self.first = {o: dict(q) for o, q in day.feed.quotes.items()}
        m.setattr(day.feed, "option_quotes", self.read)

    async def read(self, occs, expiry, max_age=30):
        self.reads.append(self.day.clock.now())
        if self.takes:
            await self.day.clock.sleep(self.takes)
        if self.until and self.day.clock.now() < self.until:
            return {}
        return {o: dict((NEW if self.moved else self.first)[o]) for o in occs}


def _limit(o) -> float:
    return abs(float(o["limit_price"]))


def _pause_unreadable(m, day, seconds, then=lambda: None):
    """From the moment the day is "entering"."""
    real, begun = day.runner.entries_paused_fn, []

    async def read():
        s = await day.session()
        if not begun and s and s["status"] == "entering":
            begun.append(day.clock.now())
            then()
        if begun and day.clock.now() < begun[0] + timedelta(seconds=seconds):
            raise OSError("database is locked")
        return await real()
    m.setattr(day.runner, "entries_paused_fn", read)
    return begun


@pytest.mark.parametrize("unread, feed_down", [(1800, 0), (1800, 600), (2, 0)])
async def test_after_an_unreadable_pause_it_goes_out_at_a_new_price(monkeypatch, tmp_path, unread, feed_down):
    """``feed_down``: seconds without a price after Pause can be read again."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices = Prices(monkeypatch, day)

    def moves():
        prices.moved = True
        if feed_down:
            prices.until = day.clock.now() + timedelta(seconds=unread + feed_down)
    begun = _pause_unreadable(monkeypatch, day, unread, moves)
    await _to(day, lambda: _entries(day))
    [order] = _entries(day)
    waited = (day.clock.now() - begun[0]).total_seconds()
    assert _limit(order) == NEW_CREDIT and unread + feed_down <= waited < unread + feed_down + 10
    await engine_manager.stop_worker(KEY)


async def test_after_a_429_it_waits_for_a_price(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices, post, busy = Prices(monkeypatch, day), day.alpaca._post, []

    def once(req):
        if not busy:
            busy.append(day.clock.now())
            prices.moved, prices.until = True, day.clock.now() + timedelta(seconds=120)
            return httpx.Response(429, json={"message": "too many requests"})
        return post(req)
    monkeypatch.setattr(day.alpaca, "_post", once)
    await _to(day, lambda: _entries(day))
    [order] = _entries(day)
    assert _limit(order) == NEW_CREDIT and day.clock.now() >= prices.until
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("what", ["the price", "a save", "Pause"])
async def test_nothing_leaves_after_the_last_entry_time(monkeypatch, tmp_path, what):
    """Something takes 20 s and ends after the last entry time."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    ends, tracked = [], []
    monkeypatch.setattr(day.runner, "_entry_deadline", lambda p: ends.append(1) or p.entry + timedelta(seconds=60))
    end = day.start + timedelta(seconds=60)
    prices, sent, post = Prices(monkeypatch, day), [], day.alpaca._post

    def noted(req):
        sent.append(day.clock.now())
        return post(req)
    monkeypatch.setattr(day.alpaca, "_post", noted)
    if what == "the price":
        begun = _pause_unreadable(monkeypatch, day, 30, lambda: setattr(prices, "takes", 25.0))
    elif what == "a save":
        track = day.runner._track

        async def slow(sess, m):
            tracked.append(m)
            await track(sess, m)
            if m.get("state") == "sending":
                await day.clock.sleep(50)
        monkeypatch.setattr(day.runner, "_track", slow)
        begun = [1]
    elif what == "Pause":
        begun = _pause_unreadable(monkeypatch, day, 3600)
    if what == "a save":
        await _to(day, lambda: tracked and tracked[-1].get("gone"))
        assert not tracked[-1].get("lost") and tracked[-1]["ref"] == tracked[0]["ref"]
    await _to(day, lambda: day.clock.now() >= end + timedelta(seconds=180))
    s = await day.session()
    assert begun and sent == [] and s["status"] == "skipped", (sent, s["status"], s["reason"])
    assert not s["data"].get("unsettled") and "lost" not in s["data"]          # it was never sent
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("first_landed", [False, True])
async def test_a_lost_order_is_sent_again_at_a_new_price_under_its_own_id(monkeypatch, tmp_path, first_landed):
    """Alpaca answers nothing for a minute and the price moves. The same id goes out at the new
    price; when the first request did land, the day works with that order at its old price."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    prices, post, sent = Prices(monkeypatch, day), day.alpaca._post, []

    def lose(req):
        body = json.loads(req.content)
        sent.append((day.clock.now(), body["client_order_id"], abs(float(body["limit_price"]))))
        if (day.clock.now() - sent[0][0]).total_seconds() < 60:
            if len(sent) == 1:
                prices.moved = True
                if first_landed:
                    late.append(req)
            raise httpx.ConnectError("Alpaca can't be reached", request=req)
        if late:
            post(late.pop())                     # it had landed, and shows only now
        return post(req)
    late = []
    monkeypatch.setattr(day.alpaca, "_post", lose)
    seen = []
    note = day.runner._as_posted

    def as_posted(o):
        seen.append(note(o)[0])
        return note(o)
    monkeypatch.setattr(day.runner, "_as_posted", as_posted)
    await _to(day, lambda: _entries(day))
    assert len({ref for _, ref, _ in sent}) == 1 and len(_entries(day)) == 1
    assert sent[0][2] == OLD_CREDIT and sent[-1][2] == NEW_CREDIT
    [order] = _entries(day)
    assert _limit(order) == (OLD_CREDIT if first_landed else NEW_CREDIT)
    await _to(day, lambda: seen)
    assert seen[-1] == _limit(order)             # the app knows at which price it works
    if first_landed:                             # so it is replaced at the new one
        await _to(day, lambda: len(_entries(day)) == 2)
        assert [o["status"] for o in _entries(day)] == ["canceled", "new"]
        assert _limit(_entries(day)[-1]) == NEW_CREDIT
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("why", ["Pause", "the price"])
async def test_a_lost_order_that_landed_is_found_while_the_entry_waits(monkeypatch, tmp_path, why):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices, post, sent = Prices(monkeypatch, day), day.alpaca._post, []
    real = day.runner.entries_paused_fn

    async def paused():
        if sent and why == "Pause":
            raise OSError("database is locked")
        return await real()
    monkeypatch.setattr(day.runner, "entries_paused_fn", paused)

    def lose(req):
        sent.append(day.clock.now())
        if why == "the price":
            prices.until = day.clock.now() + timedelta(hours=1)
        late.append(req)
        raise httpx.ReadTimeout("the reply never came", request=req)
    late = []
    monkeypatch.setattr(day.alpaca, "_post", lose)
    await _to(day, lambda: sent)
    while (day.clock.now() - sent[0]).total_seconds() < 12:
        await day.clock.sleep(0)
    post(late[0])
    await _finish(day, 1)
    s = await day.session()
    assert s["status"] == "open" and s["data"]["open_qty"] == 1 and len(_entries(day)) == 1
    assert len(_said(day, "the order arrived")) == 1
    await engine_manager.stop_worker(KEY)


async def test_an_ordinary_entry_reads_its_price_once_before_the_order(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices = Prices(monkeypatch, day)
    await _to(day, lambda: _entries(day))
    before = [t for t in prices.reads if t <= day.clock.now()]
    assert len(before) == 1, before
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("reads", [0.0, 20.0])       # seconds the new price itself takes
@pytest.mark.parametrize("saves", [8.0, 12.0])
async def test_a_slow_save_gets_a_new_price_for_the_same_id(monkeypatch, tmp_path, saves, reads):
    """The price moves while the order's id is saved. It leaves at the new one, under the one id."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices, track, refs, saved, sent = Prices(monkeypatch, day), day.runner._track, [], [], []
    new_ref, post = day.runner.broker.new_ref, day.alpaca._post

    async def slow(sess, m):
        await track(sess, m)
        if m.get("state") == "sending":
            saved.append(day.clock.now())
            if len(saved) == 1:
                prices.moved, prices.takes = True, reads
            await day.clock.sleep(saves if len(saved) < 4 else 0)

    async def ref(*a):
        refs.append(await new_ref(*a))
        return refs[-1]

    def noted(req):
        sent.append(day.clock.now())
        return post(req)
    monkeypatch.setattr(day.runner, "_track", slow)
    monkeypatch.setattr(day.runner.broker, "new_ref", ref)
    monkeypatch.setattr(day.alpaca, "_post", noted)
    await _to(day, lambda: _entries(day))
    [order] = _entries(day)
    assert _limit(order) == NEW_CREDIT and len(refs) == 1 and refs[0] in order["client_order_id"]
    assert (sent[0] - prices.reads[-1]).total_seconds() - reads < 5
    if saves + reads < 10:                       # else the new price comes first
        assert (sent[0] - saved[-1]).total_seconds() < 10
    await _finish(day, 1)
    s = await day.session()
    assert s["status"] == "open" and not s["data"].get("unsettled") and "lost" not in s["data"]
    await engine_manager.stop_worker(KEY)


async def test_a_slow_save_and_then_no_price_sends_nothing(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    prices, track, slept = Prices(monkeypatch, day), day.runner._track, []

    async def slow(sess, m):
        await track(sess, m)
        if m.get("state") == "sending" and not slept:
            prices.moved, prices.until = True, day.clock.now() + timedelta(seconds=300)
            slept.append(1)
            await day.clock.sleep(8)
    monkeypatch.setattr(day.runner, "_track", slow)
    await _to(day, lambda: slept and day.clock.now() >= prices.until - timedelta(seconds=30))
    assert _entries(day) == [] and not (await day.session())["data"]["unsettled"]
    await _to(day, lambda: _entries(day))
    assert day.clock.now() >= prices.until and _limit(_entries(day)[0]) == NEW_CREDIT
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.parametrize("takes", [5, 6, 20])
async def test_slow_reads_of_pause_never_keep_the_entry_from_its_end(monkeypatch, tmp_path, takes, landed):
    """Every read of Pause takes that long and succeeds: the order goes out all the same, a lost
    one is found, and nothing is left "entering" after the last entry time."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    end = day.start + timedelta(seconds=120 if takes < 10 else 300)
    monkeypatch.setattr(day.runner, "_entry_deadline", lambda p: end)
    real, post, sent, late = day.runner.entries_paused_fn, day.alpaca._post, [], []

    async def slow():
        s = await day.session()
        if s and s["status"] == "entering":
            await day.clock.sleep(takes)
        return await real()
    monkeypatch.setattr(day.runner, "entries_paused_fn", slow)

    def noted(req):
        sent.append(day.clock.now())
        if landed and len(sent) == 1:
            late.append(req)
            raise httpx.ReadTimeout("the reply never came", request=req)
        if late:
            post(late.pop())
        return post(req)
    monkeypatch.setattr(day.alpaca, "_post", noted)
    await _to(day, lambda: day.clock.now() >= end + timedelta(seconds=90))
    s = await day.session()
    assert sent and max(sent) < end and s["status"] == "skipped", (sent, s["status"], s["reason"])
    assert {o["status"] for o in _entries(day)} == {"canceled"}
    await engine_manager.stop_worker(KEY)
