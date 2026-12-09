"""ADR-0012: QQQ books a same-day fee estimate of $0.04 per option contract per fill
(each leg of each entry, close and Alpaca liquidation fill; none on a worthless expiry).
Each leg row's P&L is net of its own fees (like XSP), the session's realized_pnl stays
the sum of the legs, data.fees holds the running total and data.fees_status is
"estimated"; the expiry path uses the same estimate."""
from datetime import timedelta

import pytest

from app.strategies.qqq_credit_spread import expiry, store
from app.strategies.qqq_credit_spread.store import row_fee
from tests.test_qqq_expiry import (AFTER_DEC1, DEC1, KEY as EKEY, P660, P661, _nta,
                                   _pin_ledger_clock)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_short_only_liquidation import _broker_close, _fill, _sized
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed,
                                          ITM_QUOTES, day_bars, make, run_until, trades)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

FEE = 0.04


def test_row_fee_counts_opened_plus_filled_contracts():
    assert row_fee(FEE, 2, False, None, final_fill=True) == 0.16      # 2 in + 2 out
    assert row_fee(FEE, 2, False, None, final_fill=False) == 0.08     # expired: 2 in only
    assert row_fee(FEE, 2, True, 51, final_fill=True) == 4.08         # 51 in + 51 out
    assert row_fee(FEE, 2, True, 51, final_fill=False) == 4.00        # 51 in + 49 out
    assert row_fee(0.0, 2, False, None, final_fill=True) == 0.0


async def _spread_to_the_close(max_contracts=2):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=max_contracts, fees_per_contract=FEE)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    return clock, feed, broker, r


@pytest.mark.asyncio
async def test_entry_and_close_fills_book_the_estimate_on_rows_and_session():
    clock, feed, broker, r = await _spread_to_the_close(2)
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["fees"] == 0.16 and sess["data"]["fees_status"] == "estimated"
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed"
    assert sess["data"]["fees"] == 0.32                    # 2 spreads x 2 legs x 2 fills
    short, long = await trades()
    for tr, sign in ((short, 1), (long, -1)):
        gross = sign * (tr.entry_price - tr.exit_price) * tr.quantity * 100
        assert tr.pnl == pytest.approx(gross - 0.16, abs=0.01)   # net of its own fees
    assert sess["realized_pnl"] == pytest.approx(short.pnl + long.pnl, abs=0.01)


@pytest.mark.asyncio
async def test_alpacas_liquidation_is_a_fill_and_the_blended_exit_stays_gross():
    """1 of 2 liquidated by Alpaca at 15:45, the other closed by the app: 4 fills."""
    clock, feed, broker, r = await _spread_to_the_close(2)
    await run_until(r, clock, PLAN.final_close - timedelta(minutes=5))
    broker.liquidate(qty=1, remaining=1)
    feed.quotes = {k: dict(v) for k, v in feed.quotes.items()}
    await run_until(r, clock, PLAN.close + timedelta(minutes=3), max_steps=800)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "closed" and sess["data"]["fees"] == 0.32
    short, long = await trades()
    assert short.quantity == long.quantity == 2
    for tr, sign in ((short, 1), (long, -1)):
        gross = sign * (tr.entry_price - tr.exit_price) * 2 * 100   # the blended price
        assert tr.pnl == pytest.approx(gross - 0.16, abs=0.02)      # = gross - fees
    assert sess["realized_pnl"] == pytest.approx(short.pnl + long.pnl, abs=0.01)


@pytest.mark.asyncio
async def test_booked_fees_hook_reports_the_session_total():
    from app.strategies.qqq_credit_spread import QqqCreditSpreadStrategy
    clock, feed, broker, r = await _spread_to_the_close(2)
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY                                         # the runner tests' key
    assert await strat.booked_fees(DAY) == 0.16
    assert await strat.booked_fees(DAY - timedelta(days=1)) == 0.0


# --- the expiry path: the same estimate ---------------------------------------------------
@pytest.mark.asyncio
async def test_worthless_expiry_books_only_the_entry_fees(broker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", FEE)
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    sess["data"].update(fees=0.08, fees_status="estimated")   # as the runner booked at entry
    await store.save(sess)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(await store.get_session(EKEY, DEC1), now=AFTER_DEC1)
    assert out["status"] == "settled"
    assert out["data"]["expiry"]["fees"] == 0.08            # 1 in per leg; expiry is free
    assert out["realized_pnl"] == 25.0 - 0.08
    assert out["data"]["fees"] == 0.08                      # no new fill
    from tests.test_qqq_expiry import _trades
    short, long = await _trades()
    assert (short.pnl, long.pnl) == (45.0 - 0.04, -20.0 - 0.04)
    assert round(short.pnl + long.pnl, 2) == out["realized_pnl"]


@pytest.mark.asyncio
async def test_a_leg_liquidated_in_the_expiry_path_is_a_fill(broker, monkeypatch):  # noqa: F811
    """Short closed by Alpaca's liquidation at 0.30 (a fill), the long expires (free)."""
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", FEE)
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    sess["data"].update(fees=0.08, fees_status="estimated")
    await store.save(sess)
    broker["orders"]["liq"] = _broker_close("liq", [(P661, "buy", 1, 0.30)])
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(await store.get_session(EKEY, DEC1), now=AFTER_DEC1)
    assert out["status"] == "settled"
    assert out["data"]["fees"] == 0.12                      # + 0.04 for the liquidation fill
    assert out["data"]["expiry"]["fees"] == 0.12            # short 1 in + 1 out, long 1 in
    assert out["realized_pnl"] == round(-5.0 - 0.12, 2)
