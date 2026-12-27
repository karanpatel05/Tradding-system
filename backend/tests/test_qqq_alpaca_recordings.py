"""What the app sends to Alpaca on whole made-up QQQ days.

Each day runs the real runner and order code against a stand-in Alpaca and compares every
request, in order, with a saved file. If one of these fails, the app now sends Alpaca
something different: if that is on purpose, save the day again in the same PR and give the reason
(tests/alpaca_recording.py says how)."""
import asyncio
import contextlib
import signal
from datetime import timedelta

import pytest

from app.routers import dashboard
from tests.qqq_alpaca_day import LONG, SHORT, open_day

# Orders go to the stand-in only; the guard itself (ADR-0029) is not touched. ``armed``
# is undone after every test, and conftest checks that it was.
pytestmark = pytest.mark.usefixtures("armed")
LIMIT = 60                                     # seconds for one day; it takes about one


class TooLong(BaseException):
    """Not an ``Exception``, so no ``except`` in the app can swallow it."""


@contextlib.contextmanager
def _time_limit(seconds: float):
    """Real time, main thread only (``signal.signal`` raises elsewhere); no limit on a system
    without SIGALRM. A stop that lands in a background task doesn't end the test, so it comes
    again every 5 s, and one that nothing raised fails the test at the end."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return
    fired = []

    def stop(*_):
        fired.append(1)
        raise TooLong(f"the day took more than {seconds} s")
    handler = signal.signal(signal.SIGALRM, stop)
    timer = signal.setitimer(signal.ITIMER_REAL, seconds, 5)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, handler)
    assert not fired, f"the day took more than {seconds} s"


@pytest.fixture(autouse=True)
def _never_hangs():
    with _time_limit(LIMIT):
        yield


@pytest.mark.parametrize("wait", ["idle", "busy"])
def test_the_time_limit_stops_a_wait_and_leaves_nothing_behind(wait):
    async def hang():
        while True:
            try:
                await (asyncio.Event().wait() if wait == "idle" else asyncio.sleep(0))
            except Exception:  # noqa: BLE001 - as the app does: it must not swallow the stop
                pass
    before = signal.getsignal(signal.SIGALRM)
    with pytest.raises(TooLong), _time_limit(0.2):
        asyncio.run(hang())
    assert signal.getsignal(signal.SIGALRM) is before
    assert signal.getitimer(signal.ITIMER_REAL)[1] == 5      # this test's own limit is back


@pytest.mark.asyncio
@pytest.mark.parametrize("ending, status, pnl", [
    ("worthless", "settled", 32.92), ("max_loss", "settled", -67.08), ("between", "shares_open", None)])
async def test_filled_at_the_first_try_and_held_to_expiry(monkeypatch, tmp_path, ending, status, pnl):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(16, 6)
    row = await day.session()
    assert row["status"] == "expiry_pending" and row["data"]["filled_credit"] == 0.33
    day.alpaca.expire(ending)
    await day.next_morning()
    row = await day.session()
    assert (row["status"], row["realized_pnl"]) == (status, pnl)
    day.check(f"qqq_held_{ending}")


@pytest.mark.asyncio
async def test_the_entry_is_re_priced_until_it_fills(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=("rest", "rest", "fill"))
    quotes = day.feed.quotes

    async def falling(occs, expiry, max_age=30):
        """The short's bid falls a cent every 4 seconds from 10:30."""
        down = max(0, int((day.clock.now() - day.start).total_seconds() // 4)) * 0.01
        return {o: {**quotes[o], **({"bid": round(0.80 - down, 2), "mid": round(0.82 - down, 2)}
                                    if o == SHORT else {})} for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", falling)
    await day.until(11, 0)
    row = await day.session()
    assert row["status"] == "open" and len(day.alpaca.orders) == 3
    day.check("qqq_repriced_entry")


@pytest.mark.asyncio
async def test_a_partial_fill_then_the_rest(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=(1, "fill"), qty=3)
    quotes = day.feed.quotes
    await day.until(10, 29, 59)
    quotes_at = {**quotes, SHORT: {**quotes[SHORT], "bid": 0.79}}

    async def one_cent_lower(occs, expiry, max_age=30):
        q = quotes_at if day.alpaca.orders else quotes
        return {o: dict(q[o]) for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", one_cent_lower)
    await day.until(11, 0)
    row = await day.session()
    assert row["status"] == "open" and row["data"]["open_qty"] == 3
    day.check("qqq_partial_fill")


async def _falling(day, monkeypatch) -> None:
    quotes = day.feed.quotes

    async def a_cent_per_order(occs, expiry, max_age=30):
        down = 0.01 * min(2, len(day.alpaca.orders))
        return {o: dict(quotes[o], bid=round(0.80 - down, 2)) if o == SHORT else dict(quotes[o])
                for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", a_cent_per_order)


@pytest.mark.asyncio
async def test_ten_spreads_that_fill_in_three_parts(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=(3, 4, "fill"), qty=10)
    await _falling(day, monkeypatch)
    await day.until(16, 6)
    assert (await day.session())["data"]["open_qty"] == 10
    day.alpaca.expire("max_loss")
    await day.next_morning()
    assert (await day.session())["status"] == "settled"
    day.check("qqq_ten_in_parts")


@pytest.mark.asyncio
async def test_kill_with_three_of_ten_held(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=(3, "rest", "rest", "fill"), qty=10)
    await _falling(day, monkeypatch)
    worker = asyncio.ensure_future(day.until(16, 6))
    while day.clock.now() < day.start + timedelta(seconds=40):
        assert not worker.done()
        await day.clock.sleep(0)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert (await day.session())["data"]["open_qty"] == 3
    day.rec.mark("kill")
    assert (await dashboard.kill_switch())["fully_flat"]
    assert day.alpaca._net() == {}
    day.check("qqq_kill_three_of_ten")


@pytest.mark.asyncio
async def test_the_entrys_reply_is_lost(monkeypatch, tmp_path):
    """The order lands and fills, but the reply never comes: it is looked up, never resent
    under a new reference."""
    day = await open_day(monkeypatch, tmp_path, plan=("lost",))
    await day.until(11, 0)
    row = await day.session()
    assert row["status"] == "open" and row["data"]["open_qty"] == 1
    assert len(day.alpaca.orders) == 1
    day.check("qqq_lost_reply")


@pytest.mark.asyncio
async def test_the_entrys_reply_is_lost_and_then_it_is_paused(monkeypatch, tmp_path):
    """The order landed, no retry gets through, and the user presses Pause: nothing more is
    sent, and the order is found by the app's own reference."""
    day = await open_day(monkeypatch, tmp_path, plan=("lost",))
    day.alpaca.lose_sends = 1000

    async def paused():
        return day.clock.now() >= day.start + timedelta(seconds=25)
    day.runner.entries_paused_fn = paused
    await day.until(11, 0)
    row = await day.session()
    assert row["status"] == "open" and row["data"]["open_qty"] == 1
    assert len(day.alpaca.orders) == 1
    day.check("qqq_lost_reply_then_paused")


@pytest.mark.asyncio
async def test_alpaca_closes_the_spread_itself(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 45)
    day.rec.mark("Alpaca closes it")
    day.alpaca.liquidate(0.90, 0.40)
    await day.until(16, 6)
    row = await day.session()
    assert row["status"] == "closed" and row["data"]["broker_liquidation"]["debit"] == 0.5
    await day.next_morning()
    day.check("qqq_alpaca_closes")


@pytest.mark.asyncio
async def test_kill_with_the_spread_open(monkeypatch, tmp_path):
    from app.engine import kill_followup
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    day.rec.mark("kill")
    out = await dashboard.kill_switch()
    assert out["fully_flat"] is True
    day.rec.mark("a minute later")
    await kill_followup.second_pass(0)
    await day.next_morning()
    assert day.alpaca._net() == {}
    day.check("qqq_kill_open")


async def _entry_order_working(day) -> None:
    """Run until the entry order is at Alpaca, then stop the worker as a Kill does."""
    worker = asyncio.ensure_future(day.until(11, 0))
    try:
        while not day.alpaca.orders:
            assert not worker.done(), "the worker ended without sending an order"
            assert day.clock.now() < day.start + timedelta(minutes=1), "no order was sent"
            await day.clock.sleep(0)
    finally:                                   # also when the wait above fails
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_kill_while_the_entry_order_is_working(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=("rest",))
    await _entry_order_working(day)
    day.rec.mark("kill")
    await dashboard.kill_switch()
    assert {o["status"] for o in day.alpaca.orders.values()} == {"canceled"}
    day.check("qqq_kill_entry_working")


@pytest.mark.asyncio
async def test_kill_leaves_the_users_own_orders_and_positions_alone(monkeypatch, tmp_path):
    """The account also holds 2 more of the same long put, 50 shares and a working order,
    all placed by the user. Kill closes one of each leg and touches nothing else."""
    from app.engine import kill_followup
    day = await open_day(monkeypatch, tmp_path)
    day.alpaca.users_own()
    await day.until(14, 0)
    day.rec.mark("kill")
    await dashboard.kill_switch()
    day.rec.mark("a minute later")
    await kill_followup.second_pass(0)
    assert day.alpaca._net() == {LONG: 2} and day.alpaca.shares == 50
    assert day.alpaca.orders["own-working"]["status"] == "new"
    day.check("qqq_kill_beside_the_users_own")


@pytest.mark.asyncio
async def test_a_slow_cancel_is_waited_for(monkeypatch, tmp_path):
    """Alpaca shows ``pending_cancel`` for 5 reads before a re-price's cancel is done: the
    replacement goes out only after that."""
    day = await open_day(monkeypatch, tmp_path, plan=("rest", "fill"))
    day.alpaca.slow_cancels = 5
    quotes = day.feed.quotes

    async def a_cent_lower(occs, expiry, max_age=30):
        q = dict(quotes[SHORT], bid=0.79) if day.alpaca.orders else quotes[SHORT]
        return {o: dict(q if o == SHORT else quotes[o]) for o in occs}
    monkeypatch.setattr(day.feed, "option_quotes", a_cent_lower)
    await day.until(11, 0)
    assert [o["status"] for o in day.alpaca.orders.values()] == ["canceled", "filled"]
    day.check("qqq_slow_cancel")


@pytest.mark.asyncio
async def test_kill_waits_for_a_slow_cancel(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path, plan=("rest",))
    await _entry_order_working(day)
    day.alpaca.slow_cancels = 5
    day.rec.mark("kill")
    await dashboard.kill_switch()
    assert {o["status"] for o in day.alpaca.orders.values()} == {"canceled"}
    day.check("qqq_kill_slow_cancel")


@pytest.mark.asyncio
async def test_kill_sells_a_pin_days_shares(monkeypatch, tmp_path):
    """The short was assigned: 100 QQQ shares arrive, and a Kill the next morning sells them."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(16, 6)
    day.alpaca.expire("between")
    await day.next_morning()
    assert (await day.session())["status"] == "shares_open"
    day.rec.mark("kill")
    await day.clock.sleep(300)
    await dashboard.kill_switch()
    assert day.alpaca.shares == 0
    day.rec.mark("the next expiry pass")
    await day.expiry_pass()
    row = await day.session()
    assert row["status"] == "settled" and row["data"]["expiry"]["share_close"]["quantity"] == 100
    day.check("qqq_kill_shares")


@pytest.mark.asyncio
async def test_the_1550_close_with_hold_to_expiry_off(monkeypatch, tmp_path):
    """Not how it runs today, but the setting is still there."""
    day = await open_day(monkeypatch, tmp_path, hold=False)
    await day.until(16, 6)
    assert (await day.session())["status"] == "closed"
    day.check("qqq_close_1550")
