"""The reply to an entry order is lost and the order lands seconds later. "Not there" ends the
search only when it was asked LANDS_WITHIN after the last request ended (runner._may_land).
Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from app.engine import entry_block
from app.engine.manager import engine_manager
from app.services import strategy_controls
from app.strategies.qqq_credit_spread import logic as L, runner as run_mod, store
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.qqq_alpaca_day import DAY, KEY, LONG, SHORT
from tests.test_pause_stops_entry import _begin, _entries, _finish, _to
from tests.test_qqq_alpaca_recordings import _never_hangs  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]

LANDS = [2, 5, 12, 19, None]             # seconds after the request ended; None: never
PLANS = ["rest", "fill"]


class Late:
    """The first order's reply is lost and the order lands ``after`` seconds later. What is sent
    after it gets ``then``: "lost" never arrives, "refused" is a 403. Every lookup answers with
    what was there when it was asked, ``slow`` seconds later."""

    def __init__(self, m, day, after, then="lost", slow=0.0, on_lost=None):
        self.day, self.after, self.then, self.on_lost = day, after, then, on_lost
        self.waiting, self.sent, self.lookups = None, [], 0
        self.post, answer, call = day.alpaca._post, day.alpaca._answer, type(day.alpaca).__call__

        def answers(req):
            if self.waiting and self.due is not None and day.clock.now() >= self.due:
                landed, self.waiting = self.waiting, None
                self.post(landed)
            return answer(req)

        async def called(alpaca, req):
            out = await call(alpaca, req)
            if "by_client_order_id" in req.url.path:
                self.lookups += 1
                await day.clock.sleep(slow)
            return out
        m.setattr(day.alpaca, "_answer", answers)
        m.setattr(day.alpaca, "_post", self.lose)
        m.setattr(type(day.alpaca), "__call__", called)

    def lose(self, req):
        self.sent.append(self.day.clock.now())
        if len(self.sent) > 1 and self.then == "refused":
            return httpx.Response(403, json={"message": "not now"})
        self.waiting = req
        self.due = None if self.after is None else self.day.clock.now() + timedelta(seconds=self.after)
        if self.on_lost and len(self.sent) == 1:
            self.on_lost()
        raise httpx.ReadTimeout("the reply never came", request=req)


async def _settled(day, late, plan, after):
    """No order works any more, one spread at most is held, and the day says so."""
    s = await day.session()
    orders = _entries(day)
    assert s["data"].get("unsettled") in ([], None), s["data"]["unsettled"]
    if after is None:
        assert orders == [] and s["status"] == "skipped"
        assert (day.clock.now() - late.sent[-1]).total_seconds() >= run_mod.LANDS_WITHIN
    elif plan == "rest":
        assert {o["status"] for o in orders} == {"canceled"} and s["status"] == "skipped"
    else:
        assert [o["status"] for o in orders] == ["filled"] and s["status"] == "open"
        assert s["data"]["open_qty"] == 1
    assert day.alpaca.problems == []


@pytest.mark.parametrize("slow", [0.0, 1.5, 4.0])
@pytest.mark.parametrize("plan", PLANS)
@pytest.mark.parametrize("after", LANDS)
async def test_pause_finds_an_order_that_lands_late(monkeypatch, tmp_path, after, plan, slow):
    day = await _begin(monkeypatch, tmp_path, (plan,))
    late = Late(monkeypatch, day, after, slow=slow, on_lost=lambda: entry_block.block(KEY))
    await _to(day, lambda: late.sent)
    entry = (await strategy_controls.pause(QqqCreditSpreadStrategy()))["entry"]
    known, waited = len(_entries(day)), (day.clock.now() - late.sent[0]).total_seconds()
    if entry["order"] == "may_fill":
        assert entry["held"] is None and "may still fill" in entry["text"]
    else:                                            # said only once it is known
        assert bool(entry["held"]) == bool(day.alpaca._net())
        assert known or waited >= run_mod.LANDS_WITHIN
        assert (entry["order"] == "cancelled") == (known == 1 and plan == "rest")
    await _finish(day, 1)
    assert len(late.sent) == 1
    await _settled(day, late, plan, after)
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("plan", PLANS)
@pytest.mark.parametrize("after", LANDS)
async def test_a_refused_resend_finds_an_order_that_lands_late(monkeypatch, tmp_path, after, plan):
    day = await _begin(monkeypatch, tmp_path, (plan,))
    late = Late(monkeypatch, day, after, then="refused")
    await _to(day, lambda: late.sent)
    if plan == "rest" and after is not None:         # it is worked on like any other: end it
        await _to(day, lambda: _entries(day))
        await strategy_controls.pause(QqqCreditSpreadStrategy())
    await _finish(day, 1)
    await _settled(day, late, plan, after)
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("plan", PLANS)
@pytest.mark.parametrize("after", LANDS)
async def test_the_last_entry_time_finds_an_order_that_lands_late(monkeypatch, tmp_path, after, plan):
    """No request gets an answer until the last entry time; the last one lands after it."""
    day = await _begin(monkeypatch, tmp_path, (plan,))
    monkeypatch.setattr(day.runner, "_entry_deadline", lambda p: p.entry + timedelta(seconds=60))
    late = Late(monkeypatch, day, after)
    if after is not None:                            # only the last request reaches Alpaca
        lose = late.lose

        def last(req):
            late.waiting = None
            return lose(req)
        monkeypatch.setattr(day.alpaca, "_post", last)
    await _to(day, lambda: late.sent)
    await _finish(day, 2)
    await _settled(day, late, plan, after)
    await engine_manager.stop_worker(KEY)


def _restarted(day):
    old = day.runner
    day.runner = run_mod.QqqSpreadRunner(KEY, old.p, day.feed, type(old.broker)(KEY), day.clock,
                                         store=store, alert_fn=old.alert_fn, log_fn=old.log_fn)
    day.runner.entries_paused_fn = old.entries_paused_fn


@pytest.mark.parametrize("answered", [False, True])      # stopped during the request, or after it
@pytest.mark.parametrize("plan", PLANS)
@pytest.mark.parametrize("after", LANDS)
async def test_a_restart_finds_an_order_that_lands_late(monkeypatch, tmp_path, after, plan, answered):
    day = await _begin(monkeypatch, tmp_path, (plan,))
    late = Late(monkeypatch, day, after)
    if not answered:
        lose = late.lose

        def gone(req):
            try:
                return lose(req)
            except httpx.ReadTimeout:
                raise asyncio.CancelledError from None
        monkeypatch.setattr(day.alpaca, "_post", gone)
    await _to(day, lambda: late.sent)
    await engine_manager.stop_worker(KEY)
    await _to(day, lambda: not engine_manager.is_running(KEY))
    [saved] = (await day.session())["data"]["unsettled"]
    assert abs((datetime.fromisoformat(saved["sent_at"]) - late.sent[-1]).total_seconds()) < 1
    assert not _entries(day)
    _restarted(day)
    await engine_manager.start_worker(KEY, day.runner.run_forever())
    await _finish(day, 2)
    assert len(late.sent) == 1                           # a restart never sends a second one
    await _settled(day, late, plan, after)
    assert len(_said(day, "Alpaca's reply was lost, but the order arrived")) == (after is not None)
    assert len((await day.session())["data"].get("lost") or []) == (after is None)   # looked for on
    await engine_manager.stop_worker(KEY)


@pytest.mark.parametrize("morning", [False, True])
async def test_a_lost_order_first_looked_at_after_the_close_ends_the_day(monkeypatch, tmp_path, morning):
    """A day of an older version, without the time of the request: nothing lands after the close."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    late = Late(monkeypatch, day, None)
    await _to(day, lambda: late.sent)
    await engine_manager.stop_worker(KEY)
    await _to(day, lambda: not engine_manager.is_running(KEY))
    s = await day.session()
    s["status"], s["data"]["unsettled"] = "entering", [
        {"id": None, "ref": m["ref"], "side": "entry", "state": "unknown"}
        for m in s["data"]["unsettled"]]
    await store.save(s)
    when = L.next_session_day(DAY) if morning else DAY
    day.clock.t = datetime(when.year, when.month, when.day, *((9, 0) if morning else (16, 6)),
                           tzinfo=L.ET)
    _restarted(day)
    await day.runner.startup()
    if not morning:
        await day.runner.step()
    s = await day.session()
    assert s["status"] == "skipped" and s["data"].get("unsettled") in ([], None), s
    assert "lost" not in s["data"] and not _said(day, GIVEN_UP)        # it can't fill any more


async def test_without_a_saved_time_it_counts_from_the_first_look(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    await engine_manager.stop_worker(KEY)
    m, first = {"id": None, "ref": "r"}, day.clock.now()
    wait = run_mod.LANDS_WITHIN + run_mod.SAVED_BEFORE
    assert day.runner._may_land(m, first, DAY) and m["sent_at"] == first.isoformat()
    assert day.runner._may_land(m, first + timedelta(seconds=wait - 1), DAY)
    assert not day.runner._may_land(m, first + timedelta(seconds=wait), DAY)
    assert not day.runner._may_land({"ref": "q"}, day.runner.plan(DAY).close, DAY)


async def test_a_slow_save_is_repeated_so_the_saved_time_is_right(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    late, track, slow = Late(monkeypatch, day, None), day.runner._track, []
    before, quotes = [], day.feed.quotes

    async def steady(occs, expiry, max_age=30):          # there is always a price
        return {o: dict(quotes[o]) for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", steady)

    async def slowly(sess, m):
        await track(sess, m)
        if m.get("state") == "sending":
            before.append(datetime.fromisoformat(m["sent_at"]))
        if m.get("state") == "sending" and not slow:
            slow.append(1)
            await day.clock.sleep(15)
    monkeypatch.setattr(day.runner, "_track", slowly)
    await _to(day, lambda: late.sent)
    # The last time saved BEFORE the request: a stop during it leaves nothing newer.
    assert slow and len(before) == 2, before
    assert abs((before[-1] - late.sent[0]).total_seconds()) < 1
    await engine_manager.stop_worker(KEY)


async def test_the_time_stays_saved_when_the_lookup_fails(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    late = Late(monkeypatch, day, None, on_lost=lambda: entry_block.block(KEY))

    async def fails(ref):
        return "error", None
    monkeypatch.setattr(day.runner.broker, "order_by_ref", fails)
    await _to(day, lambda: any("state UNKNOWN" in a for a in day.alerts))
    [saved] = (await day.session())["data"]["unsettled"]
    assert abs((datetime.fromisoformat(saved["sent_at"]) - late.sent[0]).total_seconds()) < 1
    await engine_manager.stop_worker(KEY)


async def test_no_second_close_goes_out_while_a_lost_one_may_land(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    await _to(day, lambda: _entries(day))
    await _finish(day, 1)
    await engine_manager.stop_worker(KEY)
    s = await day.session()
    assert s["status"] == "open"
    at = day.clock.now()
    s["data"]["close_unsettled"] = [{"id": None, "ref": "c", "side": "close", "state": "sending",
                                     "sent_at": at.isoformat()}]
    await store.save(s)
    day.clock.t = at + timedelta(seconds=29)
    assert await day.runner._resolve_close_unsettled(s) == ("unknown", [])
    assert [m["ref"] for m in s["data"]["close_unsettled"]] == ["c"]
    day.clock.t = at + timedelta(seconds=31)
    assert await day.runner._resolve_close_unsettled(s) == ("ok", [])
    assert "close_unsettled" not in (await day.session())["data"]


@pytest.mark.parametrize("plan", PLANS)
async def test_pause_never_says_nothing_is_left_while_a_save_hangs(monkeypatch, tmp_path, plan):
    """The database needs longer than Pause waits: what the worker did isn't written yet."""
    day = await _begin(monkeypatch, tmp_path, (plan,))
    save, hang = store.save, asyncio.Event()

    async def slow(sess):
        if _entries(day):
            await hang.wait()
        await save(sess)
    monkeypatch.setattr(store, "save", slow)
    await _to(day, lambda: _entries(day))
    begin = day.clock.now()
    entry = (await strategy_controls.pause(QqqCreditSpreadStrategy()))["entry"]
    assert (day.clock.now() - begin).total_seconds() >= strategy_controls.ENTRY_WAIT
    assert entry["order"] in ("may_fill", "unknown") and entry["held"] is None
    assert "Check Alpaca" in entry["text"] and "No spread" not in entry["text"]
    hang.set()
    await _finish(day, 1)
    assert not [o for o in _entries(day) if o["status"] == "new"]
    assert (await day.session())["status"] == ("open" if plan == "fill" else "skipped")
    await engine_manager.stop_worker(KEY)


# --- an order that was given up ---------------------------------------------------------------------
async def _given_up(m, tmp_path, plan, after):
    """Paused, the reply lost, and the order lands ``after`` s later: the day is over before."""
    day = await _begin(m, tmp_path, (plan,))
    late = Late(m, day, after, on_lost=lambda: entry_block.block(KEY))
    await _to(day, lambda: late.sent)
    await strategy_controls.pause(QqqCreditSpreadStrategy())
    sess = {}

    async def skipped():
        sess.update(await day.session() or {})
        return sess.get("status") == "skipped"
    while not await skipped():
        await day.clock.sleep(0)
    assert not _entries(day) and [m["ref"] for m in sess["data"]["lost"]]
    return day, late


def _said(day, text):
    return [a for a in day.alerts if text in a and " paused: " not in a]     # not Pause's own answer


async def test_an_order_found_in_time_is_told_once_as_information(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    late = Late(monkeypatch, day, 5, on_lost=lambda: entry_block.block(KEY))
    await _to(day, lambda: late.sent)
    await _finish(day, 1)
    assert len(_said(day, "Alpaca's reply was lost, but the order arrived")) == 1
    assert "lost" not in (await day.session())["data"]
    await engine_manager.stop_worker(KEY)


async def test_a_refused_entry_that_landed_after_all_is_not_called_empty(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    Late(monkeypatch, day, 24, then="refused", slow=4)
    await _to(day, lambda: _said(day, "refused"))
    [told] = _said(day, "refused")
    held = (await day.session())["status"] == "open"
    assert ("No spread was opened" in told) != held
    await engine_manager.stop_worker(KEY)


async def test_after_giving_up_pause_says_so_and_nothing_else_changes(monkeypatch, tmp_path):
    """The paused worker ends at once, as before, and a Start isn't refused; Pause's answer no
    longer says that nothing is left."""
    day, late = await _given_up(monkeypatch, tmp_path, "rest", None)
    await _to(day, lambda: not engine_manager.is_running(KEY))
    assert day.clock.now() - day.start < timedelta(minutes=2)
    assert await QqqCreditSpreadStrategy().has_unfinished_session() is False
    out = (await strategy_controls.pause(QqqCreditSpreadStrategy()))["entry"]
    assert out["order_may_fill"] is True and out["held"] is None
    assert "Alpaca never confirmed an entry order of today" in out["text"]
    assert "No spread is held" not in out["text"]


async def test_a_held_spread_is_still_named_beside_a_given_up_order(monkeypatch):
    async def row(key, day):
        return {"status": "open", "data": {"open_qty": 1, "lost": [{"ref": "r"}]}}
    monkeypatch.setattr(store, "get_session", row)
    out = await strategy_controls._entry_left(QqqCreditSpreadStrategy())
    assert out["held"] == 1 and out["order_may_fill"] is True and "1 spread is held" in out["text"]


@pytest.mark.parametrize("slow, after", [(4, 23), (7, 26)])
async def test_a_spread_booked_without_its_orders_price_stops_the_booking(monkeypatch, tmp_path, slow, after):
    """"Not there" was asked just before it landed and filled: the ledger has it, so the day holds
    it at the limit price. The next morning says so instead of booking a wrong figure."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    late = Late(monkeypatch, day, after, slow=slow, on_lost=lambda: entry_block.block(KEY))
    await _to(day, lambda: late.sent)
    await _to(day, lambda: day.clock.now() >= day.start.replace(hour=16, minute=6)
              or not engine_manager.is_running(KEY))
    s = await day.session()
    assert s["status"] == "expiry_pending" and s["data"]["filled_credit_source"] == "limit"
    day.alpaca.expire("max_loss")
    await day.next_morning()
    s = await day.session()
    assert s["status"] == "expiry_pending" and [e for e in s["data"]["expiry_alerts"] if "order ids" in e]
    await engine_manager.stop_worker(KEY)


# --- a given-up order is told ------------------------------------------------------------------------
GIVEN_UP = "Alpaca never confirmed an entry order"


@pytest.mark.parametrize("how", ["Pause", "a refused resend", "the last entry time", "a restart"])
@pytest.mark.parametrize("lands", [None, 40])
async def test_giving_an_order_up_is_told_once(monkeypatch, tmp_path, how, lands):
    """Also when it lands and fills after that, and not again at a later start."""
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    late = Late(monkeypatch, day, lands, then="refused" if how == "a refused resend" else "lost",
                on_lost=(lambda: entry_block.block(KEY)) if how == "Pause" else None)
    if how == "the last entry time":
        monkeypatch.setattr(day.runner, "_entry_deadline", lambda p: p.entry + timedelta(seconds=60))
        if lands:
            lose = late.lose

            def last(req):                               # only the last request reaches Alpaca
                late.waiting = None
                return lose(req)
            monkeypatch.setattr(day.alpaca, "_post", last)
    await _to(day, lambda: late.sent)
    if how == "a restart":
        await engine_manager.stop_worker(KEY)
        await _to(day, lambda: not engine_manager.is_running(KEY))
        _restarted(day)
        await engine_manager.start_worker(KEY, day.runner.run_forever())
    while not ((await day.session() or {}).get("data") or {}).get("lost"):
        await day.clock.sleep(0)
    await _finish(day, 2)
    s = await day.session()
    [m] = s["data"]["lost"]
    [told] = _said(day, GIVEN_UP)
    assert m["ref"] in told and told.startswith("QQQ entry: ")
    assert "may still arrive and fill" in told and "cancel the order if it is open" in told
    assert SHORT in told and LONG in told and "1 spread(s) at most" in told
    assert not _said(day, "No spread was opened")
    await engine_manager.stop_worker(KEY)
    await _to(day, lambda: not engine_manager.is_running(KEY))
    for _ in range(2):                                   # two more starts
        _restarted(day)
        await day.runner.startup()
        await engine_manager.start_worker(KEY, day.runner.run_forever())
        await _finish(day, 1)
        await engine_manager.stop_worker(KEY)
        await _to(day, lambda: not engine_manager.is_running(KEY))
    assert len(_said(day, GIVEN_UP)) == 1


async def test_it_is_told_only_once_it_is_saved(monkeypatch, tmp_path):
    """A save that fails: the next pass gives it up again, and then it is told."""
    day = await _begin(monkeypatch, tmp_path, ("rest",))
    late = Late(monkeypatch, day, None)
    await _to(day, lambda: late.sent)
    await engine_manager.stop_worker(KEY)
    await _to(day, lambda: not engine_manager.is_running(KEY))
    day.clock.t += timedelta(minutes=1)
    save, failed = store.save, []

    async def once(s):
        if s["data"].get("lost") and not failed:
            failed.append(len(_said(day, GIVEN_UP)))
            raise OSError("database is locked")
        await save(s)
    monkeypatch.setattr(store, "save", once)
    _restarted(day)
    await engine_manager.start_worker(KEY, day.runner.run_forever())
    await _finish(day, 2)
    assert failed == [0] and len(_said(day, GIVEN_UP)) == 1
    assert len((await day.session())["data"]["lost"]) == 1
    await engine_manager.stop_worker(KEY)


async def test_an_order_that_is_found_or_refused_is_not_told_as_given_up(monkeypatch, tmp_path):
    day = await _begin(monkeypatch, tmp_path, ("fill",))
    late = Late(monkeypatch, day, 12, on_lost=lambda: entry_block.block(KEY))
    await _to(day, lambda: late.sent)
    await _finish(day, 2)
    assert (await day.session())["status"] == "open" and not _said(day, GIVEN_UP)
    await engine_manager.stop_worker(KEY)


async def test_a_reference_already_given_up_is_not_new():
    sess = {"data": {}}
    give_up = run_mod.QqqSpreadRunner._give_up
    assert [give_up(sess, r) for r in ("a", "a", "b")] == [True, False, True]
    assert sess["data"]["lost"] == [{"ref": "a"}, {"ref": "b"}]
