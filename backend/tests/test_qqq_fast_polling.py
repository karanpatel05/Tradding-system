"""ADR-0010 step 2: fast order-status reads inside each QQQ reprice window. Reads go
0.15 s, then 0.3 s x3, then 1 s; repricing (cancel-confirm + resend) still happens
only at each 15 s window's end."""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests.test_qqq_spread_runner import (LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make)

START = PLAN.entry + timedelta(seconds=5)
FILLED = {"status": "filled", "filled_qty": "2", "filled_avg_price": "-0.45",
          "legs": [{"symbol": SHORT, "filled_avg_price": "2.60"},
                   {"symbol": LONG, "filled_avg_price": "2.15"}]}


class _TimedBroker:
    """An order rests until ``fill_after`` seconds (None: never), then fills; every
    read is timestamped. ``fail_reads`` makes the first N reads fail (None)."""
    def __init__(self, clock, fill_after=None, fail_reads=0):
        self.clock, self.fill_after, self.fail_reads = clock, fill_after, fail_reads
        self.submits, self.reads, self.cancels, self.sent_at = [], [], [], {}

    async def submit_spread(self, s, l, qty, price, opening):
        oid = f"o{len(self.submits) + 1}"
        self.submits.append((self.clock.now(), round(price, 2)))
        self.sent_at[oid] = self.clock.now()
        return {"transmitted": True, "order_id": oid}

    def _elapsed(self, oid):
        return (self.clock.now() - self.sent_at[oid]).total_seconds()

    async def get_order(self, oid):
        self.reads.append(round((self.clock.now() - START).total_seconds(), 2))
        if self.fail_reads:
            self.fail_reads -= 1
            return None
        if self.fill_after is not None and self._elapsed(oid) >= self.fill_after:
            return {"id": oid, **FILLED}
        return {"id": oid, "status": "new", "filled_qty": "0"}

    async def cancel_confirmed(self, oid, wait=6.0, step=0.25):
        self.cancels.append(round((self.clock.now() - START).total_seconds(), 2))
        return {"id": oid, "status": "canceled", "filled_qty": "0"}


def _runner(**params):
    """quick_tries=0 and 15 s windows by default: these tests check the polling inside
    a window; the mid rule's 1 s tries are covered in test_qqq_mid_rule."""
    clock = FakeClock(START)
    feed = FakeFeed(clock, day_bars())
    r = make(clock, feed, FakeBroker(feed))
    r.p = QqqSpreadParams(**{"quick_tries": 0, "hold_seconds": 15.0, "entry_price": "mid",
                             **params})
    return clock, r


async def _work(r, broker, deadline_s=60, prices=(0.45,)):
    r.broker = broker
    it = iter(prices)

    async def reprice(attempt=0):
        return next(it, prices[-1])
    return await r._work_order(SHORT, LONG, 2, 0.45, True, START + timedelta(seconds=deadline_s),
                               reprice, cancel_at_deadline=True)


@pytest.mark.asyncio
async def test_a_fill_is_seen_within_a_second_not_at_the_window_end():
    clock, r = _runner()
    b = _TimedBroker(clock, fill_after=2.0)
    work = await _work(r, b)
    assert work["status"] == "filled" and work["filled"] == 2
    assert b.reads == [0.15, 0.45, 0.75, 1.05, 2.05]       # seen 0.05 s after the fill
    assert (clock.now() - START).total_seconds() == pytest.approx(2.05)


@pytest.mark.asyncio
async def test_a_fast_fill_is_seen_at_the_first_read():
    clock, r = _runner()
    b = _TimedBroker(clock, fill_after=0.1)
    work = await _work(r, b)
    assert work["status"] == "filled" and b.reads == [0.15]


@pytest.mark.asyncio
async def test_reprice_cadence_and_cancel_resend_are_unchanged():
    """An unfilled order is still re-priced only at 15 s, via cancel-confirm and a
    fresh submit; no change in between."""
    clock, r = _runner()
    b = _TimedBroker(clock)
    work = await _work(r, b, deadline_s=31, prices=(0.44, 0.43))
    assert [round((t - START).total_seconds(), 2) for t, _ in b.submits] == [0, 15, 30]
    assert [p for _, p in b.submits] == [0.45, 0.44, 0.43]
    assert b.cancels == [15, 30, 31]                       # each reprice, then the deadline
    assert work["status"] == "unfilled_by_deadline"


@pytest.mark.asyncio
async def test_reads_per_window_stay_within_the_budget():
    """One 15 s window: 4 reads in the first ~1 s, then 1/s -> 18 reads, about 72/min
    while an order works (Alpaca's account limit is 200/min)."""
    clock, r = _runner()
    b = _TimedBroker(clock)
    await _work(r, b, deadline_s=15)
    assert len(b.reads) == 18
    assert b.reads[:4] == [0.15, 0.45, 0.75, 1.05] and b.reads[-1] == 15.0
    gaps = [round(y - x, 2) for x, y in zip(b.reads, b.reads[1:])]
    assert min(gaps) >= 0.3 and max(gaps[3:]) <= 1.0


@pytest.mark.asyncio
async def test_a_failed_read_backs_off_to_the_slowest_step():
    """A failed read (rate limit, network) drops the rest of the window to 1 s reads."""
    clock, r = _runner()
    b = _TimedBroker(clock, fail_reads=1)
    await _work(r, b, deadline_s=15)
    assert b.reads[:3] == [0.15, 1.15, 2.15]
    assert len(b.reads) == 16


@pytest.mark.asyncio
async def test_empty_poll_steps_restore_one_read_per_window():
    clock, r = _runner(poll_steps=())
    b = _TimedBroker(clock, fill_after=2.0)
    work = await _work(r, b)
    assert work["status"] == "filled" and b.reads == [15.0]


def test_poll_steps_are_validated():
    assert QqqSpreadParams().validate() == []
    assert QqqSpreadParams(poll_steps=(0.05,)).validate()
    assert QqqSpreadParams(poll_steps=(20.0,)).validate()
