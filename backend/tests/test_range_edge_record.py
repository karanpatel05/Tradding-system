"""The record of range-edge's real prices (ADR-0032 section 5): what it writes, that it can't
send an order or reach Alpaca, and that the main spread's entry doesn't notice it."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.broker import ledger
from app.strategies.qqq_range_edge import record as rec
from tests import qqq_alpaca_day
from tests._subprocess import run_python
from tests.qqq_alpaca_day import LONG, SHORT, open_day
from tests.test_tt_streamer import _FakeDx

ET = rec.ET
DAY = date(2026, 11, 23)
OPEN, CLOSE = (datetime(2026, 11, 23, h, m, tzinfo=ET) for h, m in ((9, 30), (16, 0)))
SIGNAL = {"right": "P", "short_strike": 650.0, "long_strike": 649.0,
          "first_hour_high": 652.4, "first_hour_low": 647.6}
_real_sleep = asyncio.sleep


def at(h, m, s=0):
    return datetime(2026, 11, 23, h, m, s, tzinfo=ET)


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    async def sleep(self, s):
        self.t += timedelta(seconds=max(0.0, s))
        await _real_sleep(0)


class FakeQuotes:
    def __init__(self, clock, price=652.0):
        self.clock, self.px, self.first_ask, self.asked = clock, price, None, set()
        self.book = {".QQQ261123P647": (0.12, 0.14), ".QQQ261123P646": (0.07, 0.08),
                     ".QQQ261123P650": (0.44, 0.48), ".QQQ261123P649": (0.20, 0.22)}

    def want(self, symbols):
        self.first_ask = self.first_ask or self.clock.now()
        self.asked |= set(symbols)

    def quote(self, symbol):
        b = self.book.get(symbol)
        return b and {"bid": b[0], "ask": b[1], "bid_size": 5, "ask_size": 7, "age": 0.4}

    def price(self):
        return self.px and {"price": self.px, "age": 0.2}

    async def close(self):
        pass


def main_from(clock, *steps):
    """The main spread's row by time: steps = (from, status, data)."""
    async def row(day):
        assert day == DAY
        now = [(s, d) for t, s, d in steps if clock.now() >= t]
        return now[-1] if now else None
    return row


ORDERED = {"signal": SIGNAL, "unsettled": [{"id": "o1", "state": "resting"}]}
FILLED = {"signal": SIGNAL, "unsettled": []}


async def one_day(tmp_path, *steps, start=at(10, 29), quotes=None, clock=None):
    clock = clock or Clock(start)
    q = quotes or FakeQuotes(clock)
    q.clock = clock
    d = rec.DayRecord(DAY, OPEN, CLOSE, clock=clock, quotes=q, where=tmp_path,
                      row=main_from(clock, *steps), late_limit=timedelta(minutes=10))
    await d.run()
    return json.loads((tmp_path / "2026-11-23.json").read_text()), q


# --- what it writes -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_whole_day(tmp_path):
    day, q = await one_day(tmp_path, (at(10, 30), "pending", {}), (at(10, 30, 5), "entering", ORDERED),
                           (at(10, 30, 20), "open", FILLED))
    assert day["state"] == "done" and day["main_finished"] == "10:30:20"
    assert day["strikes"] == {"short": 647, "long": 646, "distance": 3, "own_short": 647,
                              "own_long": 646, "moved": 0}
    first, last = day["entry"][0], day["entry"][-1]
    assert (first["at"], last["at"], len(day["entry"])) == ("10:30:20", "10:31:59", 100)
    assert (first["edge"]["natural"], first["edge"]["mid"], first["edge"]["usable"]) == (0.04, 0.055, True)
    assert first["main"]["natural"] == 0.22 and first["edge"]["short"]["bid_size"] == 5
    assert day["before_close"]["at"] == "15:45:00" and day["before_close"]["edge"]["to_close"] == 0.07
    assert day["before_close"]["near"] is False                       # 652 is 0.77% above 647
    assert (day["expiry"]["edge"], day["expiry"]["own_strikes"], day["expiry"]["main"]) == (0, 0, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["2026-11-23.json"]        # no half file left


@pytest.mark.asyncio
async def test_a_moved_day_books_both_strikes_at_expiry(tmp_path):
    near = {**SIGNAL, "first_hour_low": 649.3}
    q = FakeQuotes(None, price=648.4)
    q.book.update({".QQQ261123P648": (0.15, 0.17)})
    day, _ = await one_day(tmp_path, (at(10, 30), "open", {"signal": near}), quotes=q)
    assert (day["strikes"]["short"], day["strikes"]["own_short"], day["strikes"]["moved"]) == (648, 649, 1)
    assert (day["expiry"]["edge"], day["expiry"]["own_strikes"], day["expiry"]["main"]) == (0, 0.6, 1)
    assert day["before_close"]["near"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("steps, status, until", [
    (((at(10, 30), "skipped", {}),), "skipped", at(10, 31)),                 # main's day is over
    ((), None, at(10, 41)),                                                  # main never started
])
async def test_without_a_signal_it_stops_for_the_day(tmp_path, steps, status, until):
    day, q = await one_day(tmp_path, *steps)
    assert (day["state"], day.get("main_status"), q.first_ask) == ("no signal", status, None)
    assert q.clock.now() < until and "entry" not in day


@pytest.mark.asyncio
async def test_missing_stale_and_crossed_quotes_are_samples_without_a_price(tmp_path):
    q = FakeQuotes(None)
    del q.book[".QQQ261123P646"]
    q.book[".QQQ261123P650"] = (0.50, 0.40)
    day, _ = await one_day(tmp_path, (at(10, 30), "open", {"signal": SIGNAL}), quotes=q)
    s = day["entry"][0]
    assert (s["edge"]["usable"], s["edge"]["natural"], s["edge"]["long"]) == (False, None, None)
    assert s["main"]["usable"] is False and day["state"] == "done"
    fresh = {"bid": .1, "ask": .2, "age": 30.0}
    assert rec.spread(fresh, fresh)["usable"] and not rec.spread({**fresh, "age": 30.1}, fresh)["usable"]
    assert not rec.spread({**fresh, "bid": None}, fresh)["usable"]


@pytest.mark.asyncio
async def test_a_restart_goes_on_with_the_days_file(tmp_path):
    class Stop(BaseException):
        pass
    clock = Clock(at(10, 29))
    real = clock.sleep

    async def dies(s):
        await real(s)
        if clock.now() > at(12, 0):
            raise Stop
    clock.sleep = dies
    row = (at(10, 30), "open", {"signal": SIGNAL})
    with pytest.raises(Stop):
        await one_day(tmp_path, row, clock=clock)
    before = json.loads((tmp_path / "2026-11-23.json").read_text())
    assert before["state"] == "started"
    after, _ = await one_day(tmp_path, row, start=at(13, 0))
    assert after["entry"] == before["entry"] and after["state"] == "done"
    again, q = await one_day(tmp_path, row, start=at(15, 59))               # nothing twice
    assert again == after and q.first_ask is None


# --- the main spread comes first -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_it_asks_for_nothing_before_mains_entry_is_finished(tmp_path):
    asked = []
    clock = Clock(at(9, 31))
    inner = main_from(clock, (at(10, 29), "pending", {}), (at(10, 30, 1), "entering", ORDERED),
                      (at(10, 30, 20), "open", {**FILLED, "entry_working": True}),     # part filled
                      (at(10, 30, 30), "open", ORDERED),                 # an end not yet confirmed
                      (at(10, 30, 40), "open", {**FILLED, "entry_working": False}))

    async def row(day):
        asked.append(clock.now())
        return await inner(day)
    q = FakeQuotes(clock)
    read = []
    real = q.quote
    q.quote = lambda s: (read.append(clock.now()), real(s))[1]
    await rec.DayRecord(DAY, OPEN, CLOSE, clock=clock, quotes=q, where=tmp_path, row=row,
                        late_limit=timedelta(minutes=10)).run()
    assert asked[0] >= at(10, 30, 3)                 # not even a read while main decides
    assert q.first_ask >= at(10, 30, 40) and read[0] >= at(10, 30, 40)


@pytest.mark.parametrize("status, data, finished", [
    ("pending", {}, False), ("entering", {}, False), ("entering", {"entry_order": {}}, False),
    ("open", {"entry_working": True}, False), ("open", {"unsettled": [{"id": "x"}]}, False),
    ("open", {}, True), ("open", {"entry_working": False, "unsettled": []}, True),
    ("skipped", {}, True), ("closed", {}, True), ("error", {}, True)])
def test_when_mains_entry_is_finished(status, data, finished):
    assert rec.entry_finished(status, data) is finished


@pytest.mark.asyncio
async def test_an_entry_that_ends_after_1032_leaves_the_rest_recorded(tmp_path):
    day, q = await one_day(tmp_path, (at(10, 30), "entering", ORDERED), (at(11, 5), "open", FILLED))
    assert day["entry"] == [] and day["main_was_entering"] and day["main_finished"] >= "11:05:00"
    assert day["state"] == "done" and day["strikes"] and day["before_close"] and day["expiry"]
    assert q.first_ask >= at(11, 5)


@pytest.mark.asyncio
async def test_an_order_whose_end_is_never_confirmed_still_leaves_1545_and_expiry(tmp_path):
    day, q = await one_day(tmp_path, (at(10, 30), "open", ORDERED))
    assert day["entry"] == [] and day["before_close"]["at"] == "15:45:00" and day["expiry"]
    assert q.first_ask >= at(15, 44)                 # main's entries end at 15:00


@pytest.mark.asyncio
async def test_after_a_restart_mains_old_entry_is_not_called_still_filling(tmp_path):
    day, _ = await one_day(tmp_path, (at(10, 30), "open", FILLED), start=at(11, 20))
    assert "main_was_entering" not in day and day["entry"] == []


@pytest.mark.parametrize("last", [600, 1200])
@pytest.mark.parametrize("day", [DAY, date(2026, 11, 27)])
def test_mains_entry_deadline_is_mains_own(monkeypatch, day, last):
    from app import config
    from app.strategies.qqq_credit_spread import logic, params, runner
    owner = next(c for c in vars(runner).values() if hasattr(c, "_entry_deadline"))
    monkeypatch.setattr(config.get_settings(), "qqq_spread_final_close_seconds", last)
    main = SimpleNamespace(p=params.QqqSpreadParams())
    plan = logic.session_plan(day, last)
    assert rec.entry_deadline(rec.session(day)[1]) == owner._entry_deadline(main, plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("finished, first_ask, checked", [
    ((12, 44, 30), (12, 44, 50), True),          # in time for the check at 12:45
    ((12, 47), None, False),                     # too late for it: nothing left to ask for
    (None, None, False)])                        # an order whose end is never confirmed
async def test_a_half_day_main_may_enter_until_1250(tmp_path, finished, first_ask, checked):
    half = date(2026, 11, 27)

    def on(*hms):
        return datetime(2026, 11, 27, *hms, tzinfo=ET)
    clock = Clock(on(10, 29))
    q = FakeQuotes(clock)
    seen = []

    async def row(day):
        seen.append(clock.now())
        over = finished is not None and clock.now() >= on(*finished)
        return ("open", FILLED) if over else ("entering", ORDERED)
    d = rec.DayRecord(half, *rec.session(half), clock=clock, quotes=q, where=tmp_path, row=row,
                      late_limit=timedelta(minutes=10))
    await d.run()
    assert (q.first_ask is None) if first_ask is None else on(*first_ask) <= q.first_ask < on(12, 45)
    assert ("before_close" in d.rec) is checked and d.rec["state"] == "done" and "expiry" in d.rec
    assert d.rec.get("no_check") == (None if checked else "entering")
    if finished is None:
        assert on(12, 50) <= seen[-1] < on(12, 51)


@pytest.mark.asyncio
async def test_a_restart_after_the_check_says_why_it_is_missing(tmp_path):
    day, q = await one_day(tmp_path, (at(10, 30), "open", FILLED), start=at(10, 29))
    path = tmp_path / "2026-11-23.json"
    path.write_text(json.dumps({**{k: v for k, v in day.items() if k not in ("before_close", "expiry")},
                                "state": "started"}))
    again, q = await one_day(tmp_path, (at(10, 30), "open", FILLED), start=at(15, 50))
    assert "no_check" not in day and again["no_check"] == "not running"
    assert "before_close" not in again and again["expiry"] and q.first_ask is None
    path.unlink()                                    # the app's first start that day
    late, _ = await one_day(tmp_path, (at(10, 30), "open", FILLED), start=at(15, 50))
    assert late["no_check"] == "not running"


@pytest.mark.asyncio
async def test_a_restart_keeps_when_main_first_finished(tmp_path):
    row = (at(10, 30), "entering", ORDERED), (at(10, 30, 20), "open", FILLED)
    first, _ = await one_day(tmp_path, *row)
    path = tmp_path / "2026-11-23.json"
    path.write_text(json.dumps({**{k: v for k, v in first.items() if k not in ("before_close", "expiry")},
                                "state": "started"}))
    again, _ = await one_day(tmp_path, (at(10, 30), "open", ORDERED), (at(13, 10), "open", FILLED),
                             start=at(13, 0))
    assert again["main_finished"] == first["main_finished"] == "10:30:20"
    assert again["main_was_entering"] is True and again["before_close"]


@pytest.mark.asyncio
async def test_near_needs_a_fresh_price(tmp_path):
    q = FakeQuotes(None)
    real = q.price
    q.price = lambda: {**real(), "age": 30.1}
    day, _ = await one_day(tmp_path, (at(10, 30), "open", FILLED), quotes=q)
    assert day["before_close"]["near"] is None and day["before_close"]["qqq"]["age"] == 30.1


class Beside:
    """The record's clock beside a main day. It never moves the main day's clock, and the main
    day only moves on once the record has done everything it had to do by then, so the two
    really overlap and the outcome doesn't depend on the machine."""

    def __init__(self, day, monkeypatch):
        self.day, self.until = day, None             # until: what the record is sleeping to
        real = day.clock.sleep

        async def in_step(seconds):
            await real(seconds)
            for _ in range(20000):
                if self.until is not None and self.until > self.now():
                    return
                await _real_sleep(0)
            raise AssertionError("the record stopped answering")
        day.clock.sleep = in_step
        monkeypatch.setattr(asyncio, "sleep", in_step)

    def now(self):
        return self.day.clock.now().astimezone(ET)

    async def sleep(self, seconds):
        self.until = self.now() + timedelta(seconds=seconds)
        while self.now() < self.until:
            await _real_sleep(0)
        self.until = None


class Stream:
    """Stands in for the app's quote stream: anything but quotes and prices fails the test."""

    def __init__(self, how):
        self.how, self.calls = how, []

    async def _ensure(self):
        return True

    def _alive(self):
        return True

    async def _ask(self, what, symbol):
        self.calls.append((what, symbol))
        if self.how == "fails":
            raise RuntimeError("no quote")
        if self.how == "hangs":
            await asyncio.Event().wait()

    async def quote(self, symbol, timeout=3.0):
        await self._ask("quote", symbol)

    async def trade_price(self, symbol, timeout=3.0):
        await self._ask("trade", symbol)

    def cached_quote(self, symbol):
        import time
        return ({"bid": .1, "ask": .12, "bid_size": 1, "ask_size": 1}, time.time()) \
            if self.how == "works" else (None, None)

    def cached_trade(self, symbol):
        import time
        return (652.0, time.time()) if self.how == "works" else (None, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("how", ["works", "fails", "hangs"])
@pytest.mark.parametrize("name", ["qqq_repriced_entry", "qqq_held_worthless", "qqq_kill_open"])
async def test_mains_recorded_days_are_identical_with_it_running(monkeypatch, tmp_path, name, how):
    """The real runner, order code and saved requests, with the record's own task beside it."""
    stream = Stream(how)
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))
    calls_at_each_order = []
    plan = ("rest", "rest", "fill") if name == "qqq_repriced_entry" else ("fill",)
    day = await open_day(monkeypatch, tmp_path, plan=plan)
    quotes, post = day.feed.quotes, day.alpaca._post

    def _post(req):
        calls_at_each_order.append(len(stream.calls))
        return post(req)
    monkeypatch.setattr(day.alpaca, "_post", _post)
    if name == "qqq_repriced_entry":
        async def falling(occs, expiry, max_age=30):
            down = max(0, int((day.clock.now() - day.start).total_seconds() // 4)) * 0.01
            return {o: {**quotes[o], **({"bid": round(0.80 - down, 2), "mid": round(0.82 - down, 2)}
                                        if o == SHORT else {})} for o in occs}
        monkeypatch.setattr(day.feed, "option_quotes", falling)
    task = asyncio.ensure_future(rec.run(clock=Beside(day, monkeypatch), where=tmp_path / "out"))
    try:
        if name == "qqq_repriced_entry":
            await day.until(11, 0)
        elif name == "qqq_held_worthless":
            await day.until(16, 6)
            day.alpaca.expire("worthless")
            await day.next_morning()
        else:
            from app.engine import kill_followup
            from app.routers import dashboard
            await day.until(14, 0)
            day.rec.mark("kill")
            assert (await dashboard.kill_switch())["fully_flat"]
            day.rec.mark("a minute later")
            await kill_followup.second_pass(0)
            await day.next_morning()
        for _ in range(200):
            await _real_sleep(0)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    day.check(name)
    entry = calls_at_each_order[:1 if name != "qqq_repriced_entry" else 3]
    assert set(entry) == {0} and stream.calls        # nothing until main's entry was over
    saved = json.loads((tmp_path / "out" / "2026-11-23.json").read_text())
    assert saved["entry"][0]["at"] < "10:31:00" and saved["entry"][0]["edge"]["usable"] is (how == "works")
    assert {what for what, _ in stream.calls} <= {"quote", "trade"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("how", ["works", "fails", "hangs"])
async def test_no_call_on_the_stream_while_main_re_prices_for_minutes(monkeypatch, tmp_path, how):
    """The dangerous time: main needs its quotes, and a failed subscribe would drop them."""
    stream, posts = Stream(how), []
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))
    day = await open_day(monkeypatch, tmp_path, plan=(*("rest",) * 40, "fill"))
    quotes, post = day.feed.quotes, day.alpaca._post

    async def moving(occs, expiry, max_age=30):
        """The short's bid moves every 4 seconds, so main cancels and sends again."""
        odd = int((day.clock.now() - day.start).total_seconds() // 4) % 2 * 0.02
        return {o: {**quotes[o], **({"bid": 0.80 - odd, "mid": 0.82 - odd} if o == SHORT else {})}
                for o in occs}

    def _post(req):
        posts.append((day.clock.now(), len(stream.calls)))
        return post(req)
    monkeypatch.setattr(day.feed, "option_quotes", moving)
    monkeypatch.setattr(day.alpaca, "_post", _post)
    task = asyncio.ensure_future(rec.run(clock=Beside(day, monkeypatch), where=tmp_path / "out"))
    try:
        await day.until(10, 45)
        for _ in range(300):
            await _real_sleep(0)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(posts) == 41 and posts[-1][0] - posts[0][0] > timedelta(minutes=2)
    assert {calls for _, calls in posts} == {0}
    assert (await day.session())["status"] == "open"
    saved = json.loads((tmp_path / "out" / "2026-11-23.json").read_text())
    assert saved["entry"] == [] and saved["main_was_entering"]
    assert datetime.strptime(saved["main_finished"], "%H:%M:%S").time() >= posts[-1][0].time()


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
async def test_a_subscribe_that_fails_after_the_entry_never_touches_main(monkeypatch, tmp_path):
    """The same day with and without a record whose every subscribe fails, to the bell."""
    async def main_day(folder, beside):
        folder.mkdir()
        ledger.reset_history_cache()                 # each day starts as a new process would
        with monkeypatch.context() as m:
            stream = Stream("fails")
            m.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))
            m.setattr(rec, "SUBSCRIBE_EVERY", 0.0)
            day = await open_day(m, folder)
            task = asyncio.ensure_future(rec.run(clock=Beside(day, m), where=folder / "out")) if beside else None
            try:
                await day.until(16, 6)
            finally:
                if task is not None:
                    assert not task.done()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            row = await day.session()
            return day.rec.render("day"), row["status"], row["data"]["filled_credit"], day.alerts, len(stream.calls)
    alone, again = await main_day(tmp_path / "a", False), await main_day(tmp_path / "c", False)
    assert alone == again                            # the comparison itself is sound
    beside = await main_day(tmp_path / "b", True)
    assert alone[:4] == beside[:4] and alone[4] == 0 and beside[4] >= 3


@pytest.mark.asyncio
async def test_a_subscription_that_hangs_holds_no_sample_and_is_asked_once(monkeypatch):
    stream = Stream("hangs")
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))
    monkeypatch.setattr(rec, "SUBSCRIBE_EVERY", 0.0)
    q = rec.Quotes()
    q.want(["a"])
    assert q.quote("a") is None and q.price() is None            # at once
    await _real_sleep(0.02)
    q.want(["a"])
    await _real_sleep(0.02)
    assert len(stream.calls) == 1 and not q._task.done()         # one at a time, and left alone
    await q.close()
    assert q._task.cancelled()


@pytest.mark.asyncio
async def test_a_failed_subscribe_is_asked_again_only_after_a_pause(monkeypatch):
    stream = Stream("fails")
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))
    monkeypatch.setattr(rec, "SUBSCRIBE_EVERY", 0.2)
    q = rec.Quotes()
    for _ in range(5):
        q.want(["a"])
        await _real_sleep(0.01)
    assert len(stream.calls) == 1
    await _real_sleep(0.2)
    q.want(["a"])
    await _real_sleep(0.01)
    assert len(stream.calls) == 2


@pytest.mark.asyncio
async def test_only_shutdown_cancels_a_call_on_the_shared_stream(monkeypatch, tmp_path):
    """Cancelled while a channel opens, the SDK leaves every later subscribe waiting without
    a limit, the main spread's too. So neither time nor the end of a day cancels one."""
    stream, clock, days = Stream("hangs"), Clock(at(9, 0)), []
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: stream))

    async def one(self):
        days.append(self.quotes)
        self.quotes.want(["a"])
        await _real_sleep(0.01)
        clock.t = self.closed
        if len(days) == 2:
            raise RuntimeError("a day that fails")
    monkeypatch.setattr(rec.DayRecord, "run", one)
    task = asyncio.ensure_future(rec.run(clock=clock, where=tmp_path))
    while len(days) < 3:
        await _real_sleep(0.005)
    assert len({id(q) for q in days}) == 1 and len(stream.calls) == 1
    held = days[0]._task
    assert not held.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert held.cancelled()


@pytest.mark.asyncio
async def test_a_subscribe_that_fails_leaves_the_connect_to_the_next_try(monkeypatch):
    """Not one more connect for each contract, on a stream that keeps dropping."""
    from app.tastytrade import streamer as st_mod
    made = []

    class Drops(_FakeDx):
        def __init__(self, session):
            super().__init__()
            made.append(self)

        async def __aenter__(self):
            return self

        async def subscribe(self, cls, symbols):
            raise RuntimeError("socket closed")

    async def session():
        return object()
    monkeypatch.setattr(st_mod, "DXLinkStreamer", Drops)
    monkeypatch.setattr(st_mod, "get_tt_session", session)
    st = st_mod.TTStreamer()
    monkeypatch.setattr(rec.Quotes, "_stream", staticmethod(lambda: st))
    q = rec.Quotes()
    q.want(["a", "b", "c"])
    await q._task
    assert len(made) == 1
    await st.teardown()


# --- it can't trade -------------------------------------------------------------------------------
WHOLE_DAY = """
import asyncio, sys, json
from datetime import datetime, timedelta
from pathlib import Path
from app.strategies.qqq_range_edge import record as r
from app.db import base
from app.db.models import QqqSpreadSession
t = [datetime(2026, 11, 23, 10, 29, tzinfo=r.ET)]
class Clock:
    def now(self): return t[0]
    async def sleep(self, s):
        t[0] += timedelta(seconds=s); await asyncio.sleep(0)
class Stream:
    async def _ensure(self): return True
    def _alive(self): return True
    async def quote(self, s, timeout=0): pass
    async def trade_price(self, s, timeout=0): pass
    def cached_quote(self, s): return {"bid": .1, "ask": .12}, __import__("time").time()
    def cached_trade(self, s): return 652.0, __import__("time").time()
r.Quotes._stream = staticmethod(lambda: Stream())
async def go():
    await base.init_db()
    async with base.session_scope() as db:
        db.add(QqqSpreadSession(strategy_key=r.MAIN_KEY, session_date=t[0].date(), status="open",
               data={"signal": {"right": "P", "short_strike": 650, "long_strike": 649,
                                "first_hour_high": 652, "first_hour_low": 647.5}}))
    task = asyncio.ensure_future(r.run(clock=Clock(), where=Path(sys.argv[1])))
    f = Path(sys.argv[1]) / "2026-11-23.json"
    for _ in range(200000):
        await asyncio.sleep(0)
        if f.exists() and json.loads(f.read_text())["state"] != "started": break
    task.cancel(); await asyncio.gather(task, return_exceptions=True)
    print(json.loads(f.read_text())["state"])
asyncio.run(go())
bad = sorted(m for m in sys.modules if m.startswith("app.broker") or m.endswith((".alpaca_executor", ".runner")))
print("LOADED", bad)
"""


def test_a_whole_day_in_a_fresh_process_loads_no_order_code_and_uses_no_network(tmp_path):
    out = run_python(WHOLE_DAY, str(tmp_path / "days"),
                     DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/own.db")
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split("\n")[:2] == ["done", "LOADED []"], out.stdout


def test_its_source_names_nothing_that_trades():
    folder = Path(rec.__file__).parent
    assert sorted(p.name for p in folder.glob("*.py")) == ["__init__.py", "entry_rules.py", "gate.py", "record.py", "rule.py",
                                                            "strategy.py"]
    for p in folder.glob("*.py"):
        if p.name in ("__init__.py", "gate.py", "strategy.py"):      # they may; they have their own tests
            continue
        imports = re.findall(r"^\s*(?:from|import)\s+(app[\w.]*)", p.read_text(), re.M)
        assert set(imports) <= {"app.strategies.qqq_range_edge", "app.tastytrade.streamer",
                                "app.db.base", "app.db.models", "app.config", "app.services"}, p.name
        assert "candles" not in re.sub(r'"""[\s\S]*?"""', "", p.read_text())


# --- the background task ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_error_ends_the_day_is_logged_once_and_never_leaves_the_task(monkeypatch, tmp_path, caplog):
    clock = Clock(at(10, 29))
    reads = []

    async def broken(day):
        reads.append(day)
        raise RuntimeError("the database is locked")
    monkeypatch.setattr(rec.DayRecord.__init__, "__kwdefaults__",
                        {**rec.DayRecord.__init__.__kwdefaults__, "row": broken})
    task = asyncio.ensure_future(rec.run(clock=clock, quotes=FakeQuotes(clock), where=tmp_path))
    while clock.now() < at(17, 0):
        assert not task.done()
        await _real_sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert reads == [DAY]
    assert len([r for r in caplog.records if "nothing more today" in r.getMessage()]) == 1
    saved = json.loads((tmp_path / "2026-11-23.json").read_text())
    assert (saved["state"], saved["error"]) == ("error", "RuntimeError")


@pytest.mark.asyncio
async def test_a_calendar_fault_is_logged_once_a_day(monkeypatch, tmp_path, caplog):
    clock = Clock(at(9, 0))
    monkeypatch.setattr(rec, "session", lambda d: 1 / 0)
    task = asyncio.ensure_future(rec.run(clock=clock, quotes=FakeQuotes(clock), where=tmp_path))
    while clock.now() < at(9, 0) + timedelta(days=1, hours=1):
        assert not task.done()
        await _real_sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len([r for r in caplog.records if "nothing more today" in r.getMessage()]) == 2


def test_it_follows_the_trading_calendar():
    friday = datetime(2026, 11, 27, 13, 1, tzinfo=ET)                 # after the half day's close
    assert rec.next_day(friday)[0] == date(2026, 11, 30)
    day, opened, closed = rec.next_day(friday - timedelta(hours=3))
    assert (day, closed.hour) == (date(2026, 11, 27), 13)
    assert rec.next_day(datetime(2026, 11, 26, 9, 0, tzinfo=ET))[0] == date(2026, 11, 27)   # Thanksgiving


def test_the_quote_names_are_the_streams_own():
    assert rec.quote_name(DAY, "P", 647.0) == ".QQQ261123P647"
    assert rec.quote_name(DAY, "C", 650.0) == ".QQQ261123C650"


def test_only_the_live_service_records():
    from app import main
    assert "range-edge-price-record" in {n for n, _ in main._background(True)}
    assert "range-edge-price-record" not in {n for n, _ in main._background(False)}


def test_the_stand_in_day_is_the_one_used_here():
    assert (qqq_alpaca_day.DAY, SHORT[-8:], LONG[-8:]) == (DAY, "00650000", "00649000")


@pytest.mark.asyncio
async def test_the_report_reads_what_the_record_writes(tmp_path):
    """The record covers the moment the report compares at (about 10:31:00)."""
    from scripts import range_edge_report as rep
    await one_day(tmp_path, (at(10, 30), "open", {"signal": SIGNAL}))
    (day,), failed = rep.recorded(tmp_path, DAY)
    assert failed is None
    assert "10:31:00" in {s["at"] for s in day["entry"]} and day["entry"][0]["at"] < rep.MOMENT[0]
    r = rep.row(day, {"2026-11-23": {"edge": 0.05, "main": 0.23}})
    assert (r["short"], r["natural"], r["by_1031"], r["shortfall"], r["main_shortfall"]) == (
        647, 0.04, True, 0.01, 0.01)
