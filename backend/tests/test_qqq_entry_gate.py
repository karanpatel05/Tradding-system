"""The questions a second QQQ spread asks before it enters (ADR-0032): where the runner asks
its gate, and what it does with each answer. The gate here is a script; the real one has its
own tests. Main has no gate: its own tests and recorded days show it does what it did."""
from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import timedelta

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
    await asyncio.sleep(0.15)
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
    while clock.now() < after(minutes=30):
        await asyncio.sleep(0)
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
        self.answers, self.landed, self.sent_at, self.looked_up = list(answers), landed, [], []

    async def submit_spread(self, s, l, qty, price, opening, ref=None):
        self.sent_at.append(self.feed.clock.now())
        if self.answers:
            return dict(self.answers.pop(0))
        return await super().submit_spread(s, l, qty, price, opening)

    async def order_by_ref(self, ref):
        self.looked_up.append(ref)
        if self.landed:
            sent = await super().submit_spread(SHORT, LONG, 1, 0.25, True)
            return "found", {"id": sent["order_id"]}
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
@pytest.mark.parametrize("landed", [True, False])
async def test_a_lost_order_is_looked_up_while_it_must_wait(landed):
    broker = Refuses(LOST, landed=landed)
    r, clock, feed, _ = a_day(broker=broker, may_send=[(PLAN.open, GO()), (after(seconds=1), WAIT("no money")),
                                                      (after(seconds=40), GO())])
    await run_until(r, clock, after(minutes=2))
    assert broker.looked_up == ["R7"] and (await row())["status"] == "open"
    assert len(broker.sent_at) == (1 if landed else 2)            # never a second one beside it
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
    while clock.now() < after(minutes=1):
        await asyncio.sleep(0)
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
    while clock.now() < after(minutes=minutes):
        await asyncio.sleep(0)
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
    while clock.now() < after(minutes=9):
        await asyncio.sleep(0)
    assert r.alerts == [f"{NAME} entry waits: somebody else holds the contract"]
    assert at and after(seconds=25) <= at[0] <= after(seconds=30)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# --- a gate that hangs never holds up a Pause -----------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["signal", "room", "may_send", "may_replace"])
async def test_a_pause_wins_over_a_gate_that_hangs(what):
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
    while not hung:
        await asyncio.sleep(0.001)
    out = len(broker.submits)
    assert out == (what == "may_replace")
    await asyncio.sleep(0.05)
    at, clock_at = time.monotonic(), clock.now()
    pressed.append(1)
    while (await row())["status"] in ("pending", "entering") and time.monotonic() - at < 4:
        await asyncio.sleep(0.01)
    assert time.monotonic() - at < 2
    assert all(c - clock_at <= timedelta(seconds=2) for c in cancelled_at)
    assert (await row())["status"] == "skipped" and len(broker.submits) == out
    assert broker.cancels == (["o1"] if out else [])
    day.cancel()
    await asyncio.gather(day, return_exceptions=True)


@pytest.mark.asyncio
async def test_while_an_order_rests_an_unanswered_question_is_not_waited_for_again():
    """The order goes on being read; the question already asked is the only one open."""
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    moving(feed, clock)
    asked = []

    async def hang(*args):
        asked.append(time.monotonic())
        await asyncio.Event().wait()
    r.gate.may_replace = hang
    runner_mod.GATE_LIMIT, limit = 0.3, runner_mod.GATE_LIMIT
    try:
        day = asyncio.ensure_future(run_until(r, clock, after(minutes=30)))
        while not asked:
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.35)
        before = clock.now()
        await asyncio.sleep(0.2)                      # real time: many reads fit into it
        assert clock.now() - before > timedelta(seconds=20) and len(asked) == 1
        assert broker.cancels == []
    finally:
        runner_mod.GATE_LIMIT = limit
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
    while clock.now() < after(seconds=last - 1):
        await asyncio.sleep(0)
    assert broker.cancels == [] and len(broker.submits) == 1
    assert all(t >= after(seconds=unread_until) for t in r.gate.times("may_replace"))   # Pause first
    while clock.now() < after(seconds=last + 30):
        await asyncio.sleep(0)
    assert broker.cancels == ["o1"] and [o["price"] for o in broker.submits] == [0.25, 0.2]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_order_rests_when_pause_stops_being_readable_while_the_gate_answers():
    r, clock, feed, broker = a_day()
    broker.fill_open = False
    moving(feed, clock)
    asked = []

    async def slow_go(*args):
        asked.append(clock.now())
        await asyncio.sleep(0.4)                      # real time: Pause is looked for meanwhile
        return GO()

    async def paused():
        if asked:
            raise OSError("database is locked")
        return False
    r.gate.may_replace, r.entries_paused_fn = slow_go, paused
    task = asyncio.ensure_future(run_until(r, clock, PLAN.close))
    while not asked:
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.6)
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
