"""The questions a second QQQ spread asks before it enters (ADR-0032): where the runner asks
its gate, and what it does with each answer. The gate here is a script; the real one has its
own tests. Main has no gate: its own tests and recorded days show it does what it did."""
from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import datetime, timedelta

import pytest

from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread import runner as runner_mod
from app.strategies.qqq_credit_spread import store
from app.strategies.qqq_credit_spread.entry_gate import Chosen, Own, Said
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock, FakeFeed,
                                          clean_db, day_bars, make, run_until)  # noqa: F401

NAME = "QQQ edge"
GO, WAIT, NO = (lambda why="": Said("go", why)), (lambda why, alert=False: Said("wait", why, alert)), (
    lambda why, alert=False: Said("no", why, alert))
SIGNAL, _ = L.first_hour_signal([b for b in day_bars() if b["time"] < PLAN.entry.timestamp() * 1000], PLAN)


class Gate:
    """Answers from a script: per question a list of (from, answer), by the clock."""

    def __init__(self, clock, **script):
        self.clock, self.asked = clock, []
        self.script = {"signal": GO(), "room": (99, ""), "may_send": GO(), "may_replace": GO(), **script}

    def _answer(self, what, *args):
        self.asked.append((what, self.clock.now(), *args))
        a = self.script[what]
        if isinstance(a, list):
            a = [x for at, x in a if self.clock.now() >= at][-1]
        if isinstance(a, Exception):
            raise a
        return a

    async def signal(self, plan, bars):
        said = self._answer("signal")
        return said if isinstance(said, Chosen) else Chosen(said, SIGNAL if said.decision == "go" else None, 1)

    async def room(self, plan, qty):
        return self._answer("room", qty)

    async def may_send(self, plan, signal, qty, own):
        return self._answer("may_send", qty, own)

    async def may_replace(self, plan, signal, remaining, more):
        return self._answer("may_replace", remaining, more)

    def times(self, what):
        return [a[1] for a in self.asked if a[0] == what]


class Feed(FakeFeed):
    """Notes every read of a price."""

    def __init__(self, clock, bars):
        super().__init__(clock, bars)
        self.reads = []

    async def option_quotes(self, occs, expiry, max_age=30):
        self.reads.append(self.clock.now())
        return await super().option_quotes(occs, expiry, max_age)

    async def prime(self, day, spot):
        self.reads.append(self.clock.now())
        return 1


def after(**kw):
    return PLAN.entry + timedelta(**kw)


def a_day(start=PLAN.open + timedelta(minutes=5), size=1, broker=None, **script):
    clock = FakeClock(start)
    feed = Feed(clock, day_bars())
    broker = broker or FakeBroker(feed)
    broker.feed = feed
    r = make(clock, feed, broker, max_contracts=size)
    r.gate, r.name, r._cap_key = Gate(clock, **script), NAME, "qqq_credit_spread"      # a key with a cap
    return r, clock, feed, broker


async def row():
    return await store.get_session(KEY, DAY)


async def comes(there):
    """Looks at every turn of the loop until it is so, however slow the machine is."""
    since = time.monotonic()
    while not there():
        assert time.monotonic() - since < 60, "it never came"
        await asyncio.sleep(0)


def holds(clock, at):
    """The clock stands still from ``at`` on. Without it a fast machine runs a waiting day on to
    the last entry time, where the runner cancels the order on purpose. Returns "it stands"."""
    held, real = asyncio.Event(), clock.sleep

    async def sleep(seconds):
        if clock.now() >= at:
            held.set()
            await asyncio.Event().wait()
        await real(seconds)
    clock.sleep = sleep
    return held


# --- go ------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_with_go_everywhere_it_enters_and_asks_in_order():
    r, clock, feed, broker = a_day()
    await run_until(r, clock, after(minutes=11))
    s = await row()
    assert s["status"] == "open" and len(broker.submits) == 1
    assert [a[0] for a in r.gate.asked] == ["signal", "room", "may_send"]
    assert r.gate.asked[-1][2:] == (1, Own())
    assert s["data"]["moved_by"] == 1 and "entry_waiting" not in s["data"]
    assert all(m.startswith(NAME) for m in r.journal + r.alerts)
    assert feed.reads[0] >= PLAN.entry                         # no 10:29 preparation


@pytest.mark.asyncio
async def test_the_day_uses_the_gates_strikes():
    other = dataclasses.replace(SIGNAL, short_strike=648.0, long_strike=647.0,
                                short_symbol=L.occ_symbol(DAY, "P", 648.0),
                                long_symbol=L.occ_symbol(DAY, "P", 647.0))
    r, clock, feed, broker = a_day(signal=Chosen(GO(), other, 0))
    feed.quotes = {other.short_symbol: {"bid": .14, "ask": .16, "mid": .15},
                   other.long_symbol: {"bid": .08, "ask": .10, "mid": .09}}
    broker.net = {other.short_symbol: 0, other.long_symbol: 0}
    await run_until(r, clock, after(minutes=11))
    assert (broker.submits[0]["s"], broker.submits[0]["l"]) == (other.short_symbol, other.long_symbol)


# --- wait ----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_it_waits_for_the_strikes_without_reading_a_price():
    r, clock, feed, broker = a_day(signal=[(PLAN.open, WAIT("the main spread is still entering")),
                                          (after(seconds=30), WAIT("XSP is entering")),
                                          (after(minutes=25), GO())])
    await run_until(r, clock, after(minutes=26))
    s = await row()
    assert s["status"] == "open" and feed.reads[0] >= after(minutes=25)
    assert s["data"]["entry_waiting"]["kind"] == "gate"
    waits = [m for m in r.journal if "waits" in m]
    assert waits == [f"{NAME} entry waits: the main spread is still entering",
                     f"{NAME} entry waits: XSP is entering"]        # once each, not every second
    assert not r.alerts


@pytest.mark.asyncio
async def test_a_wait_before_the_order_reads_the_prices_again():
    r, clock, feed, broker = a_day(may_send=[(PLAN.open, WAIT("not enough buying power")),
                                            (after(minutes=3), GO())])

    async def quotes(occs, expiry, max_age=30, real=feed.option_quotes):
        q = await real(occs, expiry, max_age)
        if clock.now() >= after(minutes=3):
            q[SHORT] = {"bid": .54, "ask": .58, "mid": .56}
        return q
    feed.option_quotes = quotes
    feed.quotes[SHORT] = {"bid": .44, "ask": .48, "mid": .46}
    await run_until(r, clock, after(minutes=4))
    assert broker.submits[0]["price"] == 0.35                     # not the 0.25 of 10:30


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["signal", "room", "may_send"])
async def test_a_wait_to_the_last_entry_time_ends_the_day_with_one_alert(what):
    why = "not enough buying power"
    r, clock, feed, broker = a_day(**{what: (None, why) if what == "room" else WAIT(why)})
    await run_until(r, clock, PLAN.final_close)
    s = await row()
    assert (s["status"], s["reason"]) == ("skipped", f"No entry today: {why}")
    assert r.alerts == [f"{NAME} entry: no entry today: {why}"] and broker.submits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [RuntimeError("made up"), Said("perhaps", "unclear"), None,
                                 Chosen(GO(), None)])
async def test_an_answer_it_cant_use_is_a_wait(bad):
    r, clock, feed, broker = a_day(signal=[(PLAN.open, bad), (after(minutes=2), GO())])
    await run_until(r, clock, after(minutes=3))
    assert (await row())["status"] == "open" and r.gate.times("room")[0] >= after(minutes=2)


@pytest.mark.asyncio
async def test_an_answer_that_never_comes_is_a_wait_and_is_never_cancelled(monkeypatch):
    monkeypatch.setattr(runner_mod, "GATE_LIMIT", 0.02)
    monkeypatch.setattr(runner_mod, "GATE_LOOK", 0.01)
    r, clock, feed, broker = a_day()
    release, calls = asyncio.Event(), []

    async def slow(plan, bars):
        calls.append(clock.now())
        await release.wait()
        return Chosen(GO(), SIGNAL)
    r.gate.signal = slow
    day = asyncio.ensure_future(run_until(r, clock, after(minutes=11)))
    await comes(lambda: calls and clock.now() > calls[0] + timedelta(seconds=30))     # looked again and again
    assert len(calls) == 1 and broker.submits == []               # asked once, still waiting
    release.set()
    await day
    assert (await row())["status"] == "open"


# --- no ------------------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("what, answer, reason, alerts", [
    ("signal", NO("the main spread has no signal"), "the main spread has no signal", 0),
    ("signal", NO("something odd", True), "something odd", 1),
    ("room", (0, "the main spread uses the whole limit"), "the main spread uses the whole limit", 0),
    ("may_send", NO("the contract is already held", True), "the contract is already held", 1)])
async def test_a_no_ends_the_day(what, answer, reason, alerts):
    r, clock, feed, broker = a_day(**{what: answer})
    await run_until(r, clock, after(minutes=11))
    s = await row()
    assert (s["status"], s["reason"], len(r.alerts)) == ("skipped", reason, alerts)
    assert broker.submits == []


@pytest.mark.asyncio
async def test_the_limit_for_both_makes_it_smaller():
    r, clock, feed, broker = a_day(size=3, room=(2, "the limit for both leaves 2"))
    await run_until(r, clock, after(minutes=11))
    assert broker.submits[0]["qty"] == 2 and (await row())["data"]["sized_qty"] == 2


# --- Pause and restarts ----------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["signal", "room", "may_send"])
async def test_a_pause_ends_every_wait(what):
    r, clock, feed, broker = a_day(**{what: (None, "x") if what == "room" else WAIT("x")})

    async def paused():
        return clock.now() >= after(minutes=5)
    r.entries_paused_fn = paused
    await run_until(r, clock, after(minutes=6))
    s = await row()
    assert s["status"] == "skipped" and "paused" in s["reason"] and broker.submits == []
    assert r.gate.asked[-1][1] <= after(minutes=5, seconds=2)


@pytest.mark.asyncio
async def test_a_restart_goes_on_waiting():
    r, clock, feed, broker = a_day(signal=WAIT("the main spread is still entering"))
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    await comes(lambda: clock.now() >= after(minutes=30))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    r, clock, feed, broker = a_day(start=clock.now() + timedelta(minutes=5))
    await run_until(r, clock, after(minutes=60))
    assert (await row())["status"] == "open" and len(broker.submits) == 1


# --- an order that is refused or lost ----------------------------------------------------------------
class Refuses(FakeBroker):
    """The first answers come from a list, then it works as always."""

    def __init__(self, *answers, landed=None):
        super().__init__(None)
        self.answers, self.landed, self.sent_at, self.looked_up, self.refs = list(answers), landed, [], [], []

    async def submit_spread(self, s, l, qty, price, opening, ref=None):
        self.sent_at.append(self.feed.clock.now())
        self.refs.append(ref)
        if self.answers:
            return dict(self.answers.pop(0))
        return await super().submit_spread(s, l, qty, price, opening)

    async def order_by_ref(self, ref):
        self.looked_up.append(ref)
        if self.landed:
            if self.landed is True:
                self.landed = (await super().submit_spread(SHORT, LONG, 1, 0.25, True))["order_id"]
            return "found", {"id": self.landed}
        return "missing", None


RATE = {"transmitted": False, "http_status": 429, "detail": "rejected by Alpaca: rate limit"}
LOST = {"transmitted": False, "unknown_state": True, "ref": "R7", "detail": "no reply"}


@pytest.mark.asyncio
async def test_after_a_refusal_it_asks_again_before_another_order():
    broker = Refuses(RATE)
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), WAIT("no money")),
                                                      (after(seconds=40), GO())])
    await run_until(r, clock, after(minutes=2))
    assert len(broker.sent_at) == 2 and broker.sent_at[1] >= after(seconds=40)
    assert (await row())["status"] == "open"
    assert feed.reads[-1] >= after(seconds=40)                    # at a fresh price


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["a refusal", "Pause can't be read"])
async def test_afterwards_the_price_is_read_anew_however_young_it_is(what):
    broker = Refuses(*[RATE] if what == "a refusal" else [])
    r, clock, feed, _ = a_day(broker=broker)
    since, pause = [], r._pause_read

    async def unread():
        if what != "a refusal" and (await row())["status"] == "entering" and not since:
            since.append(clock.now())
            return None
        return await pause()
    r._pause_read = unread
    await run_until(r, clock, after(minutes=2))
    since = since or broker.sent_at[:1]
    assert (await row())["status"] == "open"
    assert broker.sent_at[-1] - since[0] < timedelta(seconds=runner_mod.PRICE_OLD)      # by age alone it would do
    assert since[0] < feed.reads[-1] <= broker.sent_at[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [True, False])
async def test_a_lost_order_is_looked_up_while_it_must_wait(landed):
    broker = Refuses(LOST, landed=landed)
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), WAIT("no money")),
                                                      (after(seconds=40), GO())])
    await run_until(r, clock, after(minutes=2))
    assert set(broker.looked_up) == {"R7"} and (await row())["status"] == "open"
    assert len(broker.sent_at) == (1 if landed else 2)            # never a second one beside it
    assert broker.refs == ([None] if landed else [None, "R7"])     # "not there" proves nothing: the same id again
    assert len(broker.orders) == 1
    from app.broker import alpaca_client as ac
    own = [a[3] for a in r.gate.asked if a[0] == "may_send"][-1]
    assert ac.tag("R7") in own.order_ids


@pytest.mark.asyncio
async def test_a_refused_day_that_may_not_send_again_ends_unfilled():
    r, clock, feed, broker = a_day(broker=Refuses(RATE), may_send=[(PLAN.open, GO()),
                                                                 (after(seconds=1), NO("the contract is held"))])
    await run_until(r, clock, after(minutes=2))
    s = await row()
    assert s["status"] == "skipped" and "the contract is held" in s["reason"]
    assert len(r.gate.times("may_send")) == 2 and len(broker.sent_at) == 1


# --- a new price for the working order -----------------------------------------------------------------
def moving(feed, clock):
    async def quotes(occs, expiry, max_age=30, real=feed.option_quotes):
        q = await real(occs, expiry, max_age)
        if clock.now() >= after(seconds=10):
            q[SHORT] = {"bid": .39, "ask": .43, "mid": .41}       # the credit falls 0.25 -> 0.20
        return q
    feed.option_quotes = quotes


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, replaced", [(GO(), True), (WAIT("no money"), False)])
async def test_a_working_order_is_replaced_only_with_a_go(answer, replaced):
    r, clock, feed, broker = a_day(size=2, may_replace=answer)
    broker.fill_open = False
    moving(feed, clock)
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    await comes(lambda: clock.now() >= after(minutes=1))
    asked = [a[2:] for a in r.gate.asked if a[0] == "may_replace"]
    assert asked[0] == (2, 10.0)                                  # 2 spreads x 0.05 x 100
    assert ([o["price"] for o in broker.submits] == [0.25, 0.2]) is replaced
    assert (broker.cancels == []) is not replaced
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes, alerts", [(2, 0), (5, 1)])
async def test_with_an_order_out_an_alert_waits_three_minutes(minutes, alerts):
    r, clock, feed, broker = a_day(may_replace=WAIT("the account shows something else", True))
    broker.fill_open = False
    moving(feed, clock)
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    await comes(lambda: clock.now() >= after(minutes=minutes))
    assert len(r.alerts) == alerts
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_before_the_first_order_an_alert_comes_soon_and_once_but_not_for_one_failed_read():
    r, clock, feed, broker = a_day(may_send=[
        (PLAN.open, WAIT("the account can't be read", True)),
        (after(seconds=10), WAIT("somebody else holds the contract", True))])
    at, real = [], r.alert_fn

    async def alert(*args):
        at.append(clock.now())
        await real(*args)
    r.alert_fn = alert
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    await comes(lambda: clock.now() >= after(minutes=9))
    assert r.alerts == [f"{NAME} entry waits: somebody else holds the contract"]
    assert at and after(seconds=25) <= at[0] <= after(seconds=30)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# --- a gate that hangs never holds up a Pause -----------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["signal", "room", "may_send", "may_replace"])
async def test_a_pause_wins_over_a_gate_that_hangs(what, monkeypatch):
    monkeypatch.setattr(runner_mod, "GATE_LIMIT", 600)            # only the Pause can end the wait
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    moving(feed, clock)
    pressed, hung, cancelled_at = [], [], []
    cancel = broker.cancel_confirmed

    async def cancel_at(*args, **kw):
        cancelled_at.append(clock.now())
        return await cancel(*args, **kw)
    broker.cancel_confirmed = cancel_at

    async def hang(*args):
        hung.append(time.monotonic())
        await asyncio.Event().wait()

    async def paused():
        return bool(pressed)
    setattr(r.gate, what, hang)
    r.entries_paused_fn = paused
    day = asyncio.ensure_future(run_until(r, clock, after(minutes=30)))
    await comes(lambda: hung)
    out = len(broker.submits)
    assert out == (what == "may_replace")
    await asyncio.sleep(0.05)
    at, clock_at = time.monotonic(), clock.now()
    pressed.append(1)
    while (await row())["status"] in ("pending", "entering") and time.monotonic() - at < 30:
        await asyncio.sleep(0.01)
    assert all(c - clock_at <= timedelta(seconds=2) for c in cancelled_at)
    assert (await row())["status"] == "skipped" and len(broker.submits) == out
    assert broker.cancels == (["o1"] if out else [])
    day.cancel()
    await asyncio.gather(day, return_exceptions=True)


@pytest.mark.asyncio
async def test_while_an_order_rests_an_unanswered_question_is_not_waited_for_again(monkeypatch):
    """The order goes on being read; the question already asked is the only one open."""
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    moving(feed, clock)
    held, asked = holds(clock, after(minutes=2)), []

    async def hang(*args):
        asked.append(clock.now())
        await asyncio.Event().wait()
    r.gate.may_replace = hang
    monkeypatch.setattr(runner_mod, "GATE_LIMIT", 0.3)
    day = asyncio.ensure_future(run_until(r, clock, after(minutes=30)))
    try:
        await comes(lambda: asked and clock.now() > asked[0])
        monkeypatch.setattr(runner_mod, "GATE_LIMIT", 600)      # a second wait would never end here
        await asyncio.wait_for(held.wait(), 30)
        assert len(asked) == 1 and asked[0] < after(minutes=1)
        assert broker.cancels == [] and len(broker.submits) == 1
    finally:
        day.cancel()
        await asyncio.gather(day, return_exceptions=True)


# --- Pause can't be read, and the gate ------------------------------------------------------------------
def unreadable(r, clock, start, end):
    async def paused():
        if start <= clock.now() < end:
            raise OSError("database is locked")
        return False
    r.entries_paused_fn = paused


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_until, unread_until", [(90, 60), (30, 60)])
async def test_an_order_rests_while_pause_cant_be_read_and_the_gate_says_wait(wait_until, unread_until):
    """Both at once: the order stays until both allow a new price, whichever comes last."""
    r, clock, feed, broker = a_day(may_replace=[(PLAN.open, WAIT("no money")),
                                               (after(seconds=wait_until), GO())])
    broker.fill_open = False
    moving(feed, clock)
    unreadable(r, clock, after(seconds=8), after(seconds=unread_until))
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    last = max(wait_until, unread_until)
    await comes(lambda: clock.now() >= after(seconds=last - 1))
    assert broker.cancels == [] and len(broker.submits) == 1
    assert all(t >= after(seconds=unread_until) for t in r.gate.times("may_replace"))   # Pause first
    await comes(lambda: clock.now() >= after(seconds=last + 30))
    assert broker.cancels == ["o1"] and [o["price"] for o in broker.submits] == [0.25, 0.2]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_order_rests_when_pause_stops_being_readable_while_the_gate_answers():
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    moving(feed, clock)
    held, asked, looked = holds(clock, after(minutes=2)), [], asyncio.Event()

    async def slow_go(*args):
        asked.append(clock.now())
        await looked.wait()                           # Pause is looked for meanwhile
        return GO()

    async def paused():
        if asked:
            looked.set()
            raise OSError("database is locked")
        return False
    r.gate.may_replace, r.entries_paused_fn = slow_go, paused
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    await asyncio.wait_for(held.wait(), 30)
    assert len(asked) == 1 and broker.cancels == [] and len(broker.submits) == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [1, 2])
@pytest.mark.parametrize("fails", [False, True])
async def test_after_a_long_read_of_pause_the_gate_is_asked_again(read, fails):
    """The reads of Pause right before the first order (1: the day's, 2: the order's own)."""
    r, clock, feed, broker = a_day(may_send=[(PLAN.open, GO()), (after(seconds=5), WAIT("no money")),
                                            (after(seconds=60), GO())])
    reads = []

    async def paused():
        if r.gate.times("may_send"):
            reads.append(clock.now())
            if len(reads) == read:
                await clock.sleep(30)                 # the database answers late
                if fails:
                    raise OSError("database is locked")
        return False
    r.entries_paused_fn = paused
    sent, submit = [], broker.submit_spread

    async def submit_at(*args, **kw):
        sent.append(clock.now())
        return await submit(*args, **kw)
    broker.submit_spread = submit_at
    await run_until(r, clock, after(minutes=11))
    assert (await row())["status"] == "open" and len(sent) == 1 and sent[0] >= after(seconds=60)
    assert feed.reads[-1] >= after(seconds=59)        # at a fresh price


@pytest.mark.asyncio
async def test_a_read_of_pause_that_is_always_slow_ends_the_day_without_an_order():
    r, clock, feed, broker = a_day()

    async def paused():
        if r.gate.times("may_send"):
            await clock.sleep(120)
        return False
    r.entries_paused_fn = paused
    await run_until(r, clock, PLAN.close)
    assert (await row())["status"] == "skipped" and broker.submits == []


# --- the review of 405f917d ------------------------------------------------------------------------------
LAST = PLAN.entry.replace(hour=15, minute=0)


async def day_until(r, clock, end):
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close, max_steps=100_000))
    await comes(lambda: clock.now() >= end or task.done())
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_no_order_goes_out_after_the_last_entry_time_when_the_gate_answers_late():
    """Refused four times just before 15:00, and the "go" for the fifth comes at 15:00:00 or later."""
    r, clock, feed, broker = a_day(broker=Refuses(*[RATE] * 4), may_send=[
        (PLAN.open, WAIT("no money")), (LAST - timedelta(seconds=17), GO())])
    ask = r.gate.may_send

    async def slow(*a):
        if len(broker.sent_at) == 4:
            await clock.sleep(2.9)
        return await ask(*a)
    r.gate.may_send = slow
    await day_until(r, clock, LAST + timedelta(minutes=1))
    assert broker.sent_at and max(broker.sent_at) < LAST and (await row())["status"] == "skipped"


@pytest.mark.asyncio
async def test_a_working_order_isnt_replaced_after_the_last_entry_time():
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    turn, real = LAST - timedelta(seconds=2), feed.option_quotes

    async def quotes(occs, expiry, max_age=30):
        q = await real(occs, expiry, max_age)
        if clock.now() >= turn:
            q[SHORT] = {"bid": .39, "ask": .43, "mid": .41}
        return q

    async def slow_go(*a):
        await clock.sleep(2.9)
        return GO()
    feed.option_quotes, r.gate.may_replace = quotes, slow_go
    await day_until(r, clock, LAST + timedelta(minutes=1))
    assert len(broker.submits) == 1 and (await row())["status"] == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["the answer's own look at Pause", "the save as entering", "the save of its id"])
async def test_an_order_never_leaves_on_an_old_go(where):
    """Something takes 30 s between the "go" and the order: it is asked again, and the prices are read again."""
    r, clock, feed, broker = a_day()
    gave, slowed, sent, looked = [], [], [], asyncio.Event()

    async def may_send(*a):
        if where.startswith("the answer") and not gave:
            gave.append(clock.now())
            await looked.wait()                        # the answer comes while Pause is being read
        else:
            gave.append(clock.now())
        return GO()
    r.gate.may_send = may_send

    async def paused():
        if where.startswith("the answer") and gave and not slowed:
            slowed.append(1)
            looked.set()
            await asyncio.sleep(0.05)
            await clock.sleep(30)
        return False
    r.entries_paused_fn = paused

    class Store:
        def __getattr__(self, name):
            return getattr(store, name)

        async def save(self, sess):
            if where.endswith("entering") and sess["status"] == "entering" and not slowed:
                slowed.append(1)
                await clock.sleep(30)
            return await store.save(sess)
    r.store = Store()
    submit, track = broker.submit_spread, r._track

    async def new_ref(opening, qty):
        return "R1"

    async def slow_track(sess, m):
        if where.endswith("id") and m.get("state") == "sending" and not slowed:
            slowed.append(1)
            await clock.sleep(30)
        return await track(sess, m)

    async def submit_at(*a, ref=None, **kw):
        sent.append(clock.now())
        return await submit(*a, **kw)
    broker.new_ref, broker.submit_spread, r._track = new_ref, submit_at, slow_track
    await run_until(r, clock, after(minutes=5))
    assert slowed and len(sent) == 1 and (await row())["status"] == "open"
    assert sent[0] - gave[-1] < timedelta(seconds=runner_mod.GATE_OLD)
    assert sent[0] - feed.reads[-1] < timedelta(seconds=runner_mod.PRICE_OLD)


@pytest.mark.asyncio
async def test_a_wait_after_a_refusal_that_lasts_to_the_end_is_said_once():
    r, clock, feed, broker = a_day(broker=Refuses(RATE), may_send=[
        (PLAN.open, GO()), (after(seconds=1), WAIT("the contract is held by somebody"))])
    await day_until(r, clock, LAST + timedelta(minutes=1))
    assert (await row())["status"] == "skipped" and len(broker.sent_at) == 1
    assert r.alerts == [f"{NAME} entry: no further order today: the contract is held by somebody"]


@pytest.mark.asyncio
async def test_what_the_working_entry_has_filled_counts_as_its_own():
    r, clock, feed, broker = a_day(size=2)
    r._gate_ids, r._gate_fills = set(), 1
    sess = {"id": 1, "session_date": DAY, "data": {"signal": SIGNAL.to_dict(), "entry_late_fills": [{"id": "x1", "n": 1}]}}
    assert r._own(sess).held == {SHORT: -2, LONG: 2}


@pytest.mark.asyncio
async def test_the_first_hour_is_only_given_once_its_last_close_is_settled():
    r, clock, feed, broker = a_day(start=PLAN.entry)
    late = [b for b in day_bars() if b["time"] >= PLAN.entry.timestamp() * 1000]
    hour = [b for b in day_bars() if b["time"] < PLAN.entry.timestamp() * 1000]
    now = []

    async def bars(start, end):
        return now
    feed.minute_bars = bars
    now[:] = hour + late[:1]
    assert await r._settled_first_hour(PLAN) == []                       # its last close can still change
    await clock.sleep(59)
    assert await r._settled_first_hour(PLAN) == []
    await clock.sleep(1)
    assert await r._settled_first_hour(PLAN) == hour


@pytest.mark.asyncio
@pytest.mark.parametrize("time_saved", [True, False])
async def test_a_lost_order_isnt_forgotten_by_the_check_of_open_orders_either(time_saved):
    """As after a restart: "not there" 3 s after the request. Without a saved time the 20 s
    count from the first look."""
    r, clock, feed, broker = a_day(broker=Refuses())
    sess = {"id": 1, "session_date": DAY, "status": "entering", "data": {
        "signal": SIGNAL.to_dict(), "unsettled": [{"id": None, "ref": "R7", "side": "entry", "state": "unknown",
                                                      **({"sent_at": clock.now().isoformat()} if time_saved else {})}]}}

    async def none(*a):
        return []
    broker.working_orders = none
    r.store = type("S", (), {"save": staticmethod(none)})()
    await clock.sleep(3)
    await r._settle_unsettled(sess, adopt=True)
    assert [m["ref"] for m in sess["data"]["unsettled"]] == ["R7"]
    await clock.sleep(runner_mod.LANDS_WITHIN)
    await r._settle_unsettled(sess, adopt=True)
    assert len(sess["data"]["unsettled"]) == 1               # its saved time can be a few seconds early
    await clock.sleep(runner_mod.SAVED_BEFORE)
    await r._settle_unsettled(sess, adopt=True)
    assert sess["data"]["unsettled"] == []


# --- the review of 15214ddb ------------------------------------------------------------------------------
HELD = [(PLAN.open, GO()), (after(seconds=1), WAIT("no money")), (after(seconds=10), GO())]    # until the price is old


class Lands(Refuses):
    """The first request gets no reply after ``takes`` s. The order is there from ``lands`` s after
    it ended. A lookup takes ``slow`` s and answers what was true when it was asked."""

    def __init__(self, *, lands, slow=0.0, takes=0.0, then="found"):
        super().__init__(LOST)
        self.lands, self.slow, self.takes, self.then, self.ended, self.between = lands, slow, takes, then, None, False

    async def submit_spread(self, s, l, qty, price, opening, ref=None):
        clock = self.feed.clock
        if self.ended is None:
            await clock.sleep(self.takes)
            self.ended = clock.now()
        elif self.there():
            return {"transmitted": True, "order_id": await self.order(), "ref": "R7"}
        return await super().submit_spread(s, l, qty, price, opening, ref)

    def there(self):
        return (self.feed.clock.now() - self.ended).total_seconds() >= self.lands

    async def order(self):
        if not self.landed:
            self.landed = (await FakeBroker.submit_spread(self, SHORT, LONG, 1, 0.25, True))["order_id"]
        return self.landed

    async def order_by_ref(self, ref):
        self.looked_up.append(self.feed.clock.now())
        asked = (self.looked_up[-1] - self.ended).total_seconds()
        if asked < 20 <= asked + self.slow:              # the answer that would seem late enough
            self.lands = max(asked + self.slow / 2, 0.1)
            self.between = True
        found = self.there()
        if found:
            await self.order()
        await self.feed.clock.sleep(self.slow)
        if not found:
            return "missing", None
        if len([x for x in self.looked_up if (x - self.ended).total_seconds() >= self.lands]) > 1 and self.then != "found":
            return self.then, None
        return "found", {"id": self.landed, "limit_price": "-0.25"}


@pytest.mark.asyncio
@pytest.mark.parametrize("takes", [0, 30])
@pytest.mark.parametrize("slow", [0, 2.2, 7])
async def test_not_there_counts_by_when_it_was_asked(slow, takes):
    """The order lands in the middle of a lookup that was asked too early and answered late enough."""
    broker = Lands(lands=19.5, slow=slow, takes=takes)
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), NO("no more today"))])
    await run_until(r, clock, after(minutes=5), max_steps=5000)
    assert broker.between is (slow > 0) and (await row())["status"] == "open" and len(broker.orders) == 1


@pytest.mark.asyncio
async def test_a_found_order_isnt_asked_for_again():
    """One lookup finds it, the next one fails: it must not matter."""
    broker = Lands(lands=3, then="error")
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), WAIT("no money"))])
    await run_until(r, clock, after(minutes=5), max_steps=5000)
    assert (await row())["status"] == "open" and len(broker.orders) == 1 and not broker.cancels


@pytest.mark.asyncio
@pytest.mark.parametrize("prices_back", [True, False])
async def test_no_order_leaves_at_an_old_price(prices_back):
    """The price can't be read for 20 minutes after a refusal."""
    r, clock, feed, broker = a_day(broker=Refuses(RATE), may_send=HELD)
    real, end = feed.option_quotes, after(minutes=20)

    async def quotes(occs, expiry, max_age=30):
        if broker.sent_at and (clock.now() < end or not prices_back):
            return {}
        return await real(occs, expiry, max_age)
    feed.option_quotes = quotes
    await day_until(r, clock, LAST + timedelta(minutes=1) if not prices_back else after(minutes=25))
    if prices_back:
        assert len(broker.sent_at) == 2 and broker.sent_at[1] >= end and (await row())["status"] == "open"
    else:
        assert len(broker.sent_at) == 1 and (await row())["status"] == "skipped"
        assert len([a for a in r.alerts if "no order went out in time" in a]) == 1


@pytest.mark.asyncio
async def test_a_pause_ends_the_wait_for_a_price():
    r, clock, feed, broker = a_day(broker=Refuses(RATE), may_send=HELD)
    real = feed.option_quotes

    async def quotes(occs, expiry, max_age=30):
        return {} if broker.sent_at else await real(occs, expiry, max_age)

    async def paused():
        return clock.now() >= after(minutes=3)
    feed.option_quotes, r.entries_paused_fn = quotes, paused
    await run_until(r, clock, after(minutes=4), max_steps=5000)
    s = await row()
    assert s["status"] == "skipped" and "paused" in s["reason"] and len(broker.sent_at) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("takes, sent, alerts", [(4, 1, 0), (12, 0, 1)])
async def test_slow_saves_of_the_order(takes, sent, alerts):
    """A few seconds each: the order leaves. Too long for its saved time to mean anything: one alert."""
    r, clock, feed, broker = a_day()
    submit, track = broker.submit_spread, r._track

    async def new_ref(opening, qty):
        return "R1"

    async def slow(sess, m):
        if m.get("state") == "sending":
            await clock.sleep(takes)
        return await track(sess, m)

    async def plain(*a, ref=None, **kw):
        return await submit(*a, **kw)
    broker.new_ref, broker.submit_spread, r._track = new_ref, plain, slow
    await day_until(r, clock, after(minutes=8))
    assert len(broker.submits) == sent and len([a for a in r.alerts if "too long to save" in a]) == alerts


@pytest.mark.asyncio
async def test_an_alert_needs_a_wait_without_a_break_and_a_later_one_is_told_again():
    r, clock, feed, broker = a_day()
    slow = WAIT("the account can't be read in time", True)
    r._answer_at = clock.now()
    await r._gate_alert(slow)
    r._gone()                                            # a "go" in between
    await clock.sleep(20)
    await r._gate_alert(slow)
    await clock.sleep(40)                                # nothing heard for a while
    await r._gate_alert(slow)
    assert r.alerts == []
    for _ in range(40):
        await clock.sleep(1)
        await r._gate_alert(slow)
    assert len(r.alerts) == 1
    await clock.sleep(600)
    for _ in range(20):
        await clock.sleep(1)
        await r._gate_alert(slow)
    assert len(r.alerts) == 2


@pytest.mark.asyncio
async def test_the_check_of_open_orders_also_goes_by_when_it_asked():
    """Asked a second too early, answered 6 s later, and the order landed 3 s after it was asked."""
    r, clock, feed, broker = a_day(broker=Refuses())
    sent = clock.now()
    lands = sent + timedelta(seconds=runner_mod.LANDS_WITHIN + runner_mod.SAVED_BEFORE + 2)
    sess = {"id": 1, "session_date": DAY, "status": "entering", "data": {
        "signal": SIGNAL.to_dict(), "unsettled": [{"id": None, "ref": "R7", "side": "entry", "state": "unknown",
                                                  "sent_at": sent.isoformat()}]}}

    async def none(*a):
        return []

    async def look(ref):
        there = clock.now() >= lands
        await clock.sleep(6)
        return ("found", {"id": "o1"}) if there else ("missing", None)

    async def cancel(oid):
        return {"id": oid, "status": "filled", "filled_qty": "1", "filled_avg_price": "-0.25", "legs": []}
    broker.working_orders, broker.order_by_ref, broker.cancel_confirmed = none, look, cancel
    r.store = type("S", (), {"save": staticmethod(none)})()
    await clock.sleep((lands - sent).total_seconds() - 3)
    await r._settle_unsettled(sess, adopt=True)
    assert [m["ref"] for m in sess["data"]["unsettled"]] == ["R7"]
    await r._settle_unsettled(sess, adopt=True)
    assert sess["data"]["unsettled"] == [] and sess["data"]["entry_late_fills"][0]["id"] == "o1"


@pytest.mark.asyncio
async def test_the_saved_time_is_never_far_from_the_request():
    """A save of 9 s and then a gate of 4 s: together too long for the saved time, so it is saved again."""
    r, clock, feed, broker = a_day()
    saved, sent, submit, track = [], [], broker.submit_spread, r._track

    async def new_ref(opening, qty):
        return "R1"

    async def slow(sess, m):
        if m.get("sent_at") and not sent:
            saved.append(datetime.fromisoformat(m["sent_at"]))
            await clock.sleep(9 if len(saved) == 1 else 0)
        return await track(sess, m)

    async def slow_go(*a):
        await clock.sleep(4 if len(saved) == 1 else 0)
        return GO()

    async def plain(*a, ref=None, **kw):
        sent.append(clock.now())
        return await submit(*a, **kw)
    broker.new_ref, broker.submit_spread, r._track, r.gate.may_send = new_ref, plain, slow, slow_go
    await run_until(r, clock, after(minutes=5))
    assert len(saved) == 2 and len(sent) == 1
    assert sent[0] - saved[-1] < timedelta(seconds=runner_mod.SAVED_BEFORE)
