"""A QQQ spread knowingly held to expiry at max loss (12-14: 63 x 647/646P, deep ITM, the
$1.00-capped close could not fill) is shown as such, not as an error: at the 15:55 last
resort the runner records it and logs "deep ITM, resting at the $1.00 cap; expiry = max
loss"; after the close the session is "expiry_pending" with the expected P&L, what it
waits on and the day it should book; the expiry reconciler then books it "settled".
No price or order changes."""
from datetime import date, timedelta

import pytest

from app.strategies.qqq_credit_spread import expiry, store as qstore
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy, _held_fields
from tests.test_qqq_expiry import (AFTER_DEC2, C663, C664, DEC2, _nta, _pin_ledger_clock,
                                   _stock, _session)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, closing_submits, day_bars, make, run_until,
                                          store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

# The fake day is a 650/649 put spread. Deep ITM: QQQ 640; mid debit ~1.08 > the $1 cap.
DEEP = {SHORT: {"bid": 10.20, "ask": 10.40, "mid": 10.30},
        LONG: {"bid": 9.15, "ask": 9.30, "mid": 9.225}}


async def _deep_day(spot_after_1555=None):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    feed.quotes, feed.spot_price = {k: dict(v) for k, v in DEEP.items()}, 640.0
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=1), max_steps=800)
    if spot_after_1555 is not None:
        feed.spot_price = spot_after_1555
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=900)
    return r, broker, await store.get_session(KEY, DAY)


@pytest.mark.asyncio
async def test_a_deep_itm_day_is_held_to_expiry_not_an_error():
    r, broker, sess = await _deep_day()
    assert sess["status"] == "expiry_pending"
    assert sess["reason"].startswith("held to expiry at max loss")
    held = sess["data"]["held_to_expiry"]
    # credit 0.25 (mid rule in these tests), width 1, 1 lot: (0.25 - 1) x 100 = -75
    assert held["expected_pnl"] == -75.0
    assert held["settles"] == "awaiting broker exercise/assignment"
    assert held["settles_on"] == (DAY + timedelta(days=1)).isoformat()   # Mon -> Tue
    assert all(c["price"] <= 1.00 for c in closing_submits(broker))     # no price change
    assert any("deep ITM, resting at the $1.00 cap; expiry = max loss" in m for m in r.journal)
    assert not any("still open after the close (Alpaca paper)" in m for m in r.alerts)
    assert any("held to expiry at max loss" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_a_day_that_leaves_the_money_after_1555_is_still_an_error():
    """Recorded at 15:55, but QQQ ends between the strikes (pin risk): a real problem."""
    r, broker, sess = await _deep_day(spot_after_1555=649.50)
    assert sess["status"] == "error" and sess["reason"] == "position still open after the close"
    assert any("still open after the close" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_not_held_when_the_close_is_not_at_the_cap():
    """QQQ beyond both strikes but the resting close is below the cap: not marked held
    (the order can still fill); the after-close outcome is unchanged."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    broker.reject_closes = None
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    feed.spot_price = 640.0                                  # quotes stay cheap (mid 0.25)
    sess = await store.get_session(KEY, DAY)
    assert "held_to_expiry" not in sess["data"]
    assert _held_fields(sess["data"], sess["status"]) == {}


@pytest.mark.asyncio
async def test_the_api_exposes_the_held_fields():
    r, broker, sess = await _deep_day()
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    today = await strat.session_today(DAY)
    assert today["status"] == "expiry_pending"
    assert (today["held_expected_pnl"], today["held_settles"], today["held_settles_on"]) == (
        -75.0, "awaiting broker exercise/assignment", (DAY + timedelta(days=1)).isoformat())
    row = next(x for x in (await strat.status_view())["sessions"]
               if x["session_date"] == DAY.isoformat())
    assert row["status"] == "expiry_pending" and row["held_expected_pnl"] == -75.0


# --- the next morning: the expiry reconciler books it ------------------------------------
@pytest.mark.asyncio
async def test_expiry_books_an_expiry_pending_day_as_settled(broker, monkeypatch):  # noqa: F811
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await _session(broker, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                          status="expiry_pending",
                          reason="held to expiry at max loss: the spread is worth its full "
                                 "$1.00 width, so the capped close can't fill; awaiting "
                                 "broker exercise/assignment")
    assert expiry.eligible(sess, AFTER_DEC2)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["status"] == "settled" and out["realized_pnl"] == -60.0
    assert (await qstore.get_session(sess["strategy_key"], DEC2))["status"] == "settled"


@pytest.mark.asyncio
async def test_the_strategies_summary_session_block_carries_the_held_fields():
    """The Strategies page reads only the /api/strategies summary: its session block
    gets the same flat held_* fields (plus held_reason) on a held day only."""
    from app.services import strategy_directory
    r, broker, sess = await _deep_day()
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    held = await strategy_directory.held_of(strat, DAY)
    assert held == {"held_kind": "itm", "held_expected_pnl": -75.0,
                    "held_settles": "awaiting broker exercise/assignment",
                    "held_settles_on": (DAY + timedelta(days=1)).isoformat(),
                    "held_reason": sess["reason"],
                    # the max loss is the day's provisional P&L (test_qqq_provisional_max_loss)
                    "pnl_status": "provisional"}
    assert await strategy_directory.held_of(strat, DAY - timedelta(days=1)) == {}


@pytest.mark.asyncio
async def test_no_held_fields_once_the_expiry_is_booked():
    r, broker, sess = await _deep_day()
    sess["status"] = "settled"
    await store.save(sess)
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    assert await strat.held_state(DAY) == {}



@pytest.mark.asyncio
async def test_noted_at_1555_but_filled_before_1600_shows_no_held_fields():
    """CODE REVIEWER F1: QQQ comes back so the $1.00 cap becomes fillable after the note;
    the day closes normally and the dashboard must not say 'awaiting exercise'."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    feed.quotes, feed.spot_price = {k: dict(v) for k, v in DEEP.items()}, 640.0
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=1), max_steps=800)
    assert "held_to_expiry" in (await store.get_session(KEY, DAY))["data"]     # noted at 15:55
    feed.quotes = {SHORT: {"bid": 10.20, "ask": 10.40, "mid": 10.30},
                   LONG: {"bid": 9.35, "ask": 9.45, "mid": 9.40}}              # mid 0.90 < 1.00
    oid = (await store.get_session(KEY, DAY))["data"]["closes"][-1]["working_order_id"]
    await broker.get_order(oid)          # the fake fills on a read; Alpaca fills on its own
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=900)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed"
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    assert not any(k.startswith("held_") for k in await strat.session_today(DAY))
    row = next(x for x in (await strat.status_view())["sessions"]
               if x["session_date"] == DAY.isoformat())
    assert not any(k.startswith("held_") for k in row)
    assert await strat.held_state(DAY) == {}


@pytest.mark.asyncio
async def test_both_itm_but_resting_below_the_cap_is_not_noted():
    """CODE REVIEWER N1: QQQ beyond both strikes, but the order rests below the $1.00
    width (here at 0.90: zero-width quotes, the takeable equals the mid), so it can still
    fill and is not 'held to expiry'."""
    from tests.test_qqq_mid_rule import _TakeableBroker
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = _TakeableBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    broker.hold = True
    feed.quotes = {SHORT: {"bid": 10.30, "ask": 10.30, "mid": 10.30},
                   LONG: {"bid": 9.40, "ask": 9.40, "mid": 9.40}}              # mid = takeable 0.90
    feed.spot_price = 640.0
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=1), max_steps=800)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["last_resort"].get("kept_resting") is True
    assert "held_to_expiry" not in sess["data"]
