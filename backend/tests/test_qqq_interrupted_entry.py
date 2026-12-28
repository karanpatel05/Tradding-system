"""Two faults of the QQQ entry: the app stops in the middle of it, or Alpaca refuses an order.

The app stops after a QQQ entry order was sent and before the entry was finished: whenever it
comes back, the day is held, booked the next morning, and Emergency stop sells a pin day's
delivered shares. Whole made-up days against the stand-in Alpaca (tests/qqq_alpaca_day.py)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.db import base
from app.db.models import QqqSpreadSession, TradeRecord
from app.routers import dashboard
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner
from tests.qqq_alpaca_day import DAY, SHORT, open_day
from tests.test_qqq_alpaca_recordings import _entry_order_working, _never_hangs  # noqa: F401
from tests.test_qqq_fund_sizing import fs

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
NEXT = L.next_session_day(DAY)
CREDIT, FEES = 33.0, 0.08                      # $ per spread


def _new_worker(day, **changes) -> None:
    r = day.runner

    async def alert(kind, message, data=None):
        day.alerts.append(message)

    async def log(*a, **k):
        return None
    params = QqqSpreadParams(**{"max_contracts": r.p.max_contracts,
                                "hold_to_expiry": r.p.hold_to_expiry, **changes})
    day.runner = QqqSpreadRunner(r.key, params, r.feed, r.broker, r.clock, store=r.store,
                                 alert_fn=alert, log_fn=log)


async def _interrupted(monkeypatch, tmp_path, *, plan=("fill",), qty=1):
    day = await open_day(monkeypatch, tmp_path, plan=plan, qty=qty)
    await _entry_order_working(day)
    assert not (await day.session())["data"].get("entry_order")
    return day


async def _back_at(day, back: str) -> None:
    """The app is up again at this time; DAY orders ended at the bell."""
    on = NEXT if back.startswith("next") else DAY
    hour, minute = map(int, back.split()[-1].split(":"))
    now = datetime(on.year, on.month, on.day, hour, minute, tzinfo=L.ET)
    if now > day.clock.now():
        day.clock.t = now
    if on == NEXT or hour >= 16:
        for o in day.alpaca.orders.values():
            if o["status"] in ("new", "partially_filled"):
                day.alpaca._cancel(o, "canceled")
    _new_worker(day)
    if on == NEXT:
        await day.runner.startup()
    else:
        await day.until(16, 25)


async def _legs() -> list[TradeRecord]:
    async with base.session_scope() as db:
        return [t for t in (await db.execute(select(TradeRecord))).scalars() if t.symbol != "QQQ"]


BACK = ["10:31", "15:50", "16:01", "16:20", "next 08:00", "next 10:00"]


@pytest.mark.parametrize("back", BACK)
@pytest.mark.parametrize("plan, qty, held", [(("fill",), 1, 1), (("lost",), 1, 1), ((1, "fill"), 3, 1),
                                             ((2, "fill"), 3, 2), (("fill",), 10, 10)])
@pytest.mark.parametrize("ending, value", [("worthless", 0), ("max_loss", -100)])
async def test_the_day_is_booked_whenever_the_app_comes_back(monkeypatch, tmp_path, back, plan, qty,
                                                             held, ending, value):
    day = await _interrupted(monkeypatch, tmp_path, plan=plan, qty=qty)
    await _back_at(day, back)
    assert len(day.alpaca.orders) == 1                            # the rest is never sent again
    day.alpaca.expire(ending)
    await day.next_morning()
    s = await day.session()
    assert s["status"] == "settled", s["reason"]
    assert s["realized_pnl"] == pytest.approx(held * (CREDIT + value - FEES), abs=0.011)
    legs = await _legs()
    assert [(t.quantity, t.status) for t in legs] == [(held, "closed")] * 2
    assert {t.entry_time.replace(tzinfo=None).date() for t in legs} == {DAY}      # never dated today


@pytest.mark.parametrize("back", BACK)
@pytest.mark.parametrize("plan, qty, held", [(("fill",), 1, 1), ((2, "fill"), 3, 2)])
async def test_emergency_stop_sells_the_delivered_shares(monkeypatch, tmp_path, back, plan, qty, held):
    day = await _interrupted(monkeypatch, tmp_path, plan=plan, qty=qty)
    await _back_at(day, back)
    day.alpaca.expire("between")
    await day.next_morning()
    assert (await day.session())["status"] == "shares_open"
    assert day.alpaca.shares == 100 * held
    await day.clock.sleep(300)
    assert (await dashboard.kill_switch())["fully_flat"]
    assert day.alpaca.shares == 0
    await day.expiry_pass()
    s = await day.session()                                       # sold at 651, delivered at 650
    assert s["status"] == "settled"
    assert s["realized_pnl"] == pytest.approx(held * (CREDIT + 100 - FEES), abs=0.011)


@pytest.mark.parametrize("back", ["15:50", "16:01", "16:20", "next 08:00"])
@pytest.mark.parametrize("qty, closed", [(2, 1), (3, 2), (10, 6)])
@pytest.mark.parametrize("ending, value", [("worthless", 0), ("max_loss", -100), ("between", None)])
async def test_a_day_alpaca_partly_closed_is_booked_right(monkeypatch, tmp_path, back, qty, closed,
                                                          ending, value):
    """Nothing was recorded, and Alpaca closed part of it at 15:46: its part is booked at its
    price (0.50), the rest as it ends."""
    day = await _interrupted(monkeypatch, tmp_path, qty=qty)
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 15, 46, tzinfo=L.ET)
    day.alpaca.liquidate(0.90, 0.40, qty=closed)
    await _back_at(day, back)
    day.alpaca.expire(ending)
    await day.next_morning()
    s, held = await day.session(), qty - closed
    assert s["data"]["broker_liquidation"]["qty"] == closed
    booked = closed * (CREDIT - 50 - 2 * FEES) + held * (CREDIT - FEES)
    if ending == "between":
        assert s["status"] == "shares_open" and day.alpaca.shares == 100 * held
        await day.clock.sleep(300)
        assert (await dashboard.kill_switch())["fully_flat"]
        await day.expiry_pass()
        s, value = await day.session(), 100
    assert s["status"] == "settled", s["reason"]
    assert s["realized_pnl"] == pytest.approx(booked + held * value, abs=0.06)


async def test_a_close_that_does_not_explain_the_difference_stays_an_error(monkeypatch, tmp_path):
    """3 filled, 1 held, Alpaca's own close is 1: one spread is unexplained."""
    day = await _interrupted(monkeypatch, tmp_path, qty=3)
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 15, 46, tzinfo=L.ET)
    day.alpaca.liquidate(0.90, 0.40, qty=1)
    real = day.runner.broker.leg_quantities

    async def one_less(s, l):
        return tuple(n - 1 for n in await real(s, l))
    monkeypatch.setattr(day.runner.broker, "leg_quantities", one_less)
    await _back_at(day, "next 08:00")
    s = await day.session()
    assert s["status"] == "error" and s["reason"].startswith("legs still held") and await _legs() == []


async def test_a_day_alpaca_closed_in_full_is_booked_on_its_own_day(monkeypatch, tmp_path):
    """Also after a normal entry: the app is down from 15:00 until the next morning."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 0)
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 15, 46, tzinfo=L.ET)
    day.alpaca.liquidate(0.90, 0.40)
    await _back_at(day, "next 08:00")
    s = await day.session()
    assert s["status"] == "closed" and s["realized_pnl"] == pytest.approx(-17.16)
    assert {t.exit_time.replace(tzinfo=None).date() for t in await _legs()} == {DAY}


@pytest.mark.parametrize("back", ["16:01", "16:20", "next 08:00"])
@pytest.mark.parametrize("seconds", [6, 200])
async def test_an_order_that_cannot_be_read_for_a_while_is_booked_later(monkeypatch, tmp_path, back,
                                                                        seconds):
    """The order list works, the single order doesn't: never recorded at a guessed price."""
    day = await _interrupted(monkeypatch, tmp_path)
    broker, on = day.runner.broker, NEXT if back.startswith("next") else DAY
    hour, minute = map(int, back.split()[-1].split(":"))
    until = datetime(on.year, on.month, on.day, hour, minute, tzinfo=L.ET) + timedelta(seconds=seconds)
    real = broker.get_order

    async def get_order(oid):
        return None if day.clock.now() < until else await real(oid)
    monkeypatch.setattr(broker, "get_order", get_order)
    await _back_at(day, back)
    if on == NEXT:
        assert (await day.session())["status"] == "entering"           # today isn't held up
        day.clock.t += timedelta(minutes=6)
        await day.runner.step()
    day.alpaca.expire("between")
    await day.next_morning()
    assert (await day.session())["status"] == "shares_open"
    assert {t.entry_price for t in await _legs()} == {0.73, 0.40}


async def test_two_interrupted_orders_are_both_booked(monkeypatch, tmp_path):
    """The first order fills 1 of 3, its replacement 1 more; then the app stops."""
    day = await open_day(monkeypatch, tmp_path, plan=(1, 1, "rest"), qty=3)
    quotes = day.feed.quotes

    async def a_cent_lower(occs, expiry, max_age=30):
        return {o: dict(quotes[o], bid=0.79) if o == SHORT and day.alpaca.orders else dict(quotes[o])
                for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", a_cent_lower)
    worker = asyncio.ensure_future(day.until(11, 0))
    while len(day.alpaca.orders) < 2:
        assert not worker.done()
        await day.clock.sleep(0)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    await _back_at(day, "10:31")
    day.alpaca.expire("max_loss")
    await day.next_morning()
    s = await day.session()
    credits = [-float(o["limit_price"]) * 100 for o in day.alpaca.orders.values()]
    assert s["status"] == "settled" and len(credits) == 2 and credits[0] != credits[1]
    assert s["realized_pnl"] == pytest.approx(sum(credits) - 200 - 2 * FEES, abs=0.011)


async def test_a_day_left_unbooked_by_the_old_version_is_booked(monkeypatch, tmp_path):
    """Its row says "expiry_pending" and has no entry order: the first pass books it."""
    day = await _interrupted(monkeypatch, tmp_path)
    await _back_at(day, "10:31")
    day.alpaca.expire("max_loss")
    later = L.next_session_day(NEXT)
    day.clock.t = datetime(later.year, later.month, later.day, 17, 20, tzinfo=L.ET)
    await day.expiry_pass()
    assert (await day.session())["realized_pnl"] == pytest.approx(-67.08)


async def test_an_order_of_someone_else_in_the_list_is_never_booked(monkeypatch, tmp_path):
    """The ids are only where to look: the order must still carry the strategy's own tag."""
    day = await _interrupted(monkeypatch, tmp_path)
    await _back_at(day, "10:31")
    day.alpaca.expire("worthless")
    next(iter(day.alpaca.orders.values()))["client_order_id"] = "by-hand-1"
    await day.next_morning()
    assert (await day.session())["status"] == "expiry_pending"



# --- the records and the day's row are one write --------------------------------------------------
@pytest.mark.parametrize("back", ["10:31", "next 08:00"])
@pytest.mark.parametrize("breaks", ["between the two records", "after both records",
                                    "before the day's row"])
async def test_a_crash_while_recording_leaves_nothing_and_the_next_start_records_once(
        monkeypatch, tmp_path, back, breaks):
    """Nothing half-written: not a leg without its pair, not records without their day."""
    class Crash(BaseException):
        pass
    day = await _interrupted(monkeypatch, tmp_path)
    real, calls = AsyncSession.flush, []

    def on_flush(session, *_):
        """Runs inside every flush, the one of a commit included."""
        if breaks.startswith("before") and any(
                isinstance(x, QqqSpreadSession) and x.status == "open" for x in session.dirty):
            raise Crash

    async def flush(self, *a, **k):
        opening = any(isinstance(x, TradeRecord) for x in self.new)
        await real(self, *a, **k)
        calls.append(1) if opening else None
        if opening and len(calls) == {"b": 1, "a": 2}[breaks[0]] and not breaks.startswith("before"):
            raise Crash
    event.listen(Session, "before_flush", on_flush)
    try:
        with monkeypatch.context() as m:
            m.setattr(AsyncSession, "flush", flush)
            with pytest.raises(Crash):
                await _back_at(day, back)
    finally:
        event.remove(Session, "before_flush", on_flush)
    assert await _legs() == [] and (await day.session())["status"] == "entering"
    _new_worker(day)
    await (day.runner.startup() if back.startswith("next") else day.until(16, 25))
    assert [(t.side, t.quantity) for t in await _legs()] == [("sell", 1), ("buy", 1)]
    day.alpaca.expire("max_loss")
    await day.next_morning()
    assert (await day.session())["realized_pnl"] == pytest.approx(-67.08)


async def test_a_second_pass_on_a_stale_copy_opens_no_second_records(monkeypatch, tmp_path):
    day = await _interrupted(monkeypatch, tmp_path)
    stale = await day.session()                                   # still "entering"
    await _back_at(day, "10:31")
    await day.runner._reconcile_entry(stale)
    assert len(await _legs()) == 2
    s = await day.session()
    assert s["data"]["trade_ids"] == stale["data"]["trade_ids"] and s["status"] == "expiry_pending"


# --- hold to expiry off, with more than 1 spread -------------------------------------------------
@pytest.mark.parametrize("hold, position, sent", [(True, 3, 3), (False, 3, 1), (False, 1, 1)])
async def test_with_hold_off_the_day_trades_one_spread(monkeypatch, tmp_path, hold, position, sent):
    day = await open_day(monkeypatch, tmp_path, hold=hold)

    async def fund(d):
        return fs(position, position * 1000.0)
    day.runner.fund_fn = fund
    await day.until(11, 0)
    s = await day.session()
    assert s["status"] == "open" and s["data"]["open_qty"] == sent
    assert [o["qty"] for o in day.alpaca.orders.values()] == [str(sent)]
    told = [a for a in day.alerts if "hold to expiry is off" in a]
    assert len(told) == (1 if sent < position else 0)


# --- a refused entry order ------------------------------------------------------------------------
@pytest.mark.parametrize("plan, qty, refused, status, says", [
    (("fill",), 1, 1, "skipped", "No spread was opened"),
    (("rest", "fill"), 1, 2, "skipped", "No spread was opened"),
    ((1, "fill"), 3, 2, "open", "1 of 3 spread(s) filled and are held")])
async def test_a_refused_entry_order_is_alerted_at_once(monkeypatch, tmp_path, plan, qty, refused,
                                                        status, says):
    day = await open_day(monkeypatch, tmp_path, plan=plan, qty=qty)
    quotes, post, sent, told = day.feed.quotes, day.alpaca._post, [], []

    async def a_cent_lower(occs, expiry, max_age=30):
        return {o: dict(quotes[o], bid=0.79) if o == SHORT and sent else dict(quotes[o]) for o in occs}

    def refuse(req):
        sent.append(day.clock.now())
        if len(sent) == refused:
            return httpx.Response(403, json={"message": "insufficient options buying power for "
                                                        "account 9Z8Y7X6W5: $12.34 left"})
        return post(req)

    async def alert(kind, message, data=None):
        told.append((day.clock.now(), message))
    monkeypatch.setattr(day.feed, "option_quotes", a_cent_lower)
    monkeypatch.setattr(day.alpaca, "_post", refuse)
    day.runner.alert_fn = alert
    await day.until(11, 0)
    assert (await day.session())["status"] == status and len(sent) == refused
    ((at, message),) = told
    assert (at - sent[-1]).total_seconds() < 5
    assert "refused" in message and "insufficient options buying power" in message and says in message
    assert "9Z8Y7X6W5" not in message and "12.34" not in message


@pytest.mark.parametrize("filled, says", [(0, "No spread was opened"), (1, "1 of 3 spread(s) filled")])
async def test_an_order_accepted_and_then_rejected_is_alerted_too(monkeypatch, tmp_path, filled, says):
    day = await open_day(monkeypatch, tmp_path, plan=(filled or "rest",), qty=3 if filled else 1)
    post = day.alpaca._post

    def accept_then_reject(req):
        reply = post(req)
        for o in day.alpaca.orders.values():
            day.alpaca._cancel(o, "rejected")
        return reply
    monkeypatch.setattr(day.alpaca, "_post", accept_then_reject)
    await day.until(11, 0)
    (told,) = [a for a in day.alerts if "refused" in a]
    assert says in told and (await day.session())["status"] == ("open" if filled else "skipped")


async def test_a_refusal_after_the_part_was_closed_does_not_say_held(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=(1, "fill"), qty=3)
    quotes, post, sent = day.feed.quotes, day.alpaca._post, []

    async def a_cent_lower(occs, expiry, max_age=30):
        return {o: dict(quotes[o], bid=0.79) if o == SHORT and sent else dict(quotes[o]) for o in occs}

    def refuse_the_second(req):
        sent.append(1)
        if len(sent) == 2:
            day.alpaca.liquidate(0.90, 0.40, qty=1)
            return httpx.Response(403, json={"message": "no"})
        return post(req)
    monkeypatch.setattr(day.feed, "option_quotes", a_cent_lower)
    monkeypatch.setattr(day.alpaca, "_post", refuse_the_second)
    await day.until(11, 0)
    (told,) = [a for a in day.alerts if "refused" in a]
    assert (await day.session())["status"] == "closed" and "held" not in told


async def test_an_entry_that_only_runs_out_of_time_has_no_refusal_alert(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=("rest",))
    await day.until(15, 30)
    assert (await day.session())["status"] == "skipped"
    assert not [a for a in day.alerts if "refused" in a]
