"""A QQQ spread held to expiry at max loss books that loss as the day's PROVISIONAL
realized P&L once the session is over (user request 2026-12-14): the Today column, the
strategy calendar and the journal show it at once, marked ``pnl_status: "provisional"``.
The leg records stay open (the ledger still holds the legs). The next-morning expiry
reconciler books the broker's actual outcome from the P&L booked BEFORE the provisional
figure, so nothing is counted twice, and an outcome that differs (shares delivered)
replaces it as today. Between-strikes days stay "error" with nothing provisional."""
from datetime import timedelta

import pytest

from app.services import journal, strategy_directory
from app.services.strategy_summary import daily_from_sessions
from app.strategies.qqq_credit_spread import expiry, store as qstore
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.test_qqq_expiry import (AFTER_DEC2, C663, C664, DEC2, _nta, _pin_ledger_clock,
                                   _stock, _session, _trades)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_held_to_expiry import DEEP
from tests.test_qqq_spread_runner import (DAY, KEY, PLAN, FakeBroker, FakeClock, FakeFeed,
                                          day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

HELD = ("held to expiry at max loss: the spread is worth its full $1.00 width, so the "
        "capped close can't fill; awaiting broker exercise/assignment")


async def _deep_day(spot_after_1555=None, fees=0.04):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, fees_per_contract=fees)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    feed.quotes, feed.spot_price = {k: dict(v) for k, v in DEEP.items()}, 640.0
    await run_until(r, clock, PLAN.close_deadline + timedelta(minutes=1), max_steps=800)
    if spot_after_1555 is not None:
        feed.spot_price = spot_after_1555
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=900)
    return r, await store.get_session(KEY, DAY)


def _strat():
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    return strat


# --- after the close: the max loss is the day's provisional realized P&L -------------------
@pytest.mark.asyncio
async def test_a_held_day_books_its_max_loss_provisionally_after_the_close():
    r, sess = await _deep_day()
    # credit 0.25, width 1, 1 lot, fees 0.04 x 2 opening contracts: -75.00 - 0.08
    assert sess["status"] == "expiry_pending"
    assert sess["realized_pnl"] == -75.08
    prov = sess["data"]["provisional_pnl"]
    assert (prov["pnl"], prov["base"], prov["status"]) == (-75.08, None, "provisional")
    assert prov["reason"] == "max loss, awaiting broker exercise/assignment"
    assert sess["data"]["held_to_expiry"]["expected_pnl"] == -75.08   # 15:55 agrees
    # The legs stay open: the broker still holds them until exercise/assignment.
    legs = await qstore.leg_records(sess["data"]["trade_ids"])
    assert {legs["sell"]["status"], legs["buy"]["status"]} == {"open"}
    assert any("provisional P&L $-75.08 booked" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_the_provisional_loss_shows_in_today_the_calendar_and_the_journal():
    await _deep_day()
    strat = _strat()
    assert await strat.session_pnl_today(DAY) == -75.08                  # Today column
    today = await strat.session_today(DAY)
    assert (today["realized_pnl"], today["pnl_status"]) == (-75.08, "provisional")
    held = await strategy_directory.held_of(strat, DAY)                 # session block
    assert held["pnl_status"] == "provisional"
    day = daily_from_sessions(await strat.session_rows())[DAY.isoformat()]  # calendar
    assert (day["pnl"], day["pnl_status"]) == (-75.08, "provisional")
    cal = await journal.get_calendar(DAY, DAY)                           # journal
    assert len(cal) == 1
    assert (cal[0]["realized_pnl"], cal[0]["pnl_status"], cal[0]["provisional_pnl"]) == (
        -75.08, "provisional", -75.08)
    detail = await journal.get_day_detail(DAY)
    assert (detail["realized_pnl"], detail["pnl_status"]) == (-75.08, "provisional")


@pytest.mark.asyncio
async def test_a_day_between_the_strikes_books_nothing_provisional():
    """Pin risk (QQQ ends between the strikes): still an error, P&L unknown."""
    r, sess = await _deep_day(spot_after_1555=649.50)
    assert sess["status"] == "error" and sess["realized_pnl"] is None
    assert "provisional_pnl" not in sess["data"]
    assert (await journal.get_day_detail(DAY))["realized_pnl"] == 0.0
    assert "pnl_status" not in (await journal.get_day_detail(DAY))


def test_an_iron_fly_expiry_pending_day_is_unchanged():
    """XSP's expiry_pending rows carry no QQQ marker: no P&L shown, as before."""
    rows = daily_from_sessions([{"session_date": "2026-12-14", "status": "expiry_pending",
                                 "realized_pnl": -5.0}])
    assert rows["2026-12-14"]["pnl"] is None and "pnl_status" not in rows["2026-12-14"]


# --- the next morning: the reconciler adjusts from provisional to actual ------------------
async def _provisional_dec2(broker, pnl, base=None):  # noqa: F811
    sess = await _session(broker, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                          status="expiry_pending", reason=HELD)
    sess["data"]["provisional_pnl"] = {"pnl": pnl, "base": base, "status": "provisional",
                                       "reason": qstore.PROVISIONAL_REASON}
    sess["realized_pnl"] = pnl
    await store.save(sess)
    return await store.get_session(sess["strategy_key"], DEC2)


def _exercised(broker):  # noqa: F811
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]


@pytest.mark.asyncio
async def test_the_reconciler_confirms_the_provisional_figure_without_double_counting(
        broker, monkeypatch):  # noqa: F811
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await _provisional_dec2(broker, -60.0)      # (0.40 credit - 1.00) x 100
    assert (await journal.get_calendar(DEC2, DEC2))[0]["realized_pnl"] == -60.0
    _exercised(broker)
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["status"] == "settled" and out["realized_pnl"] == -60.0    # not -120
    prov = out["data"]["provisional_pnl"]
    assert (prov["status"], prov["actual"], prov["adjustment"]) == ("confirmed", -60.0, 0.0)
    assert out["reason"].endswith("(matches the provisional max loss)")
    # The journal now carries the closed legs on the same day, and no provisional entry.
    cal = await journal.get_calendar(DEC2, DEC2)
    assert cal[0]["realized_pnl"] == -60.0 and "pnl_status" not in cal[0]
    detail = await journal.get_day_detail(DEC2)
    assert detail["realized_pnl"] == -60.0 and "pnl_status" not in detail
    # The marker stays on the row (status "confirmed") but the calendar day is booked,
    # no longer provisional (CODE REVIEWER N1).
    rows = await qstore.recent_sessions(out["strategy_key"], 10)
    day = daily_from_sessions(rows)[DEC2.isoformat()]
    assert (day["pnl"], day["status"]) == (-60.0, "settled") and "pnl_status" not in day


@pytest.mark.asyncio
async def test_the_reconciler_adds_the_actual_to_what_was_booked_before(broker, monkeypatch):  # noqa: F811
    """A partial close booked -10 before 15:55; the provisional total was -70 (base -10):
    the actual settlement (-60 on the held lot) lands on -70, never -130."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await _provisional_dec2(broker, -70.0, base=-10.0)
    _exercised(broker)
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["status"] == "settled" and out["realized_pnl"] == -70.0


@pytest.mark.asyncio
async def test_a_different_actual_adjusts_the_provisional_figure(broker, monkeypatch):  # noqa: F811
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await _provisional_dec2(broker, -61.0)      # e.g. a fee estimate that differs
    _exercised(broker)
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["realized_pnl"] == -60.0
    prov = out["data"]["provisional_pnl"]
    assert (prov["status"], prov["actual"], prov["adjustment"]) == ("adjusted", -60.0, 1.0)
    assert "provisional $-61.00 adjusted by $+1.00" in out["reason"]


@pytest.mark.asyncio
async def test_delivered_shares_replace_the_provisional_figure_and_alert(broker, monkeypatch):  # noqa: F811
    """An after-hours move leaves the long unexercised: shares are delivered. The P&L is
    unknown until the shares are closed (as today), the provisional figure is marked
    superseded and drops out of the journal, and the share alert goes out as today."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await _provisional_dec2(broker, -60.0)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXP", C664, -1, "exp", DEC2)]
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "short",
                            "avg_entry_price": "663", "asset_class": "us_equity"}]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    assert out["status"] == "shares_open" and out["realized_pnl"] is None
    assert out["data"]["provisional_pnl"]["status"] == "superseded"
    assert "pnl_status" not in (await journal.get_day_detail(DEC2))
    day = daily_from_sessions(await qstore.recent_sessions(out["strategy_key"], 10))[DEC2.isoformat()]
    assert day["pnl"] is None and "pnl_status" not in day
    assert any("Delivered -100 QQQ shares" in m for _, m in broker["alerts"])
    short, long, shares = await _trades()
    assert (short.status, long.status, shares.status) == ("closed", "closed", "open")


@pytest.mark.asyncio
async def test_live_positions_carry_the_provisional_figure_after_the_close(broker, monkeypatch):  # noqa: F811
    """/api/strategies/live-positions and the session block read the holdings snapshot:
    after the close the expired legs leave the open list (expiry_unconfirmed) and the
    day's realized P&L is the provisional max loss, marked."""
    from datetime import datetime, timezone
    from app.services import strategy_positions
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    await _provisional_dec2(broker, -60.0)
    strat = QqqCreditSpreadStrategy()                   # key qqq_credit_spread, as live
    after_close = datetime(2026, 12, 2, 21, 10, tzinfo=timezone.utc)      # 16:10 ET
    snap = await strategy_positions.tracked_holdings(strat, after_close)
    assert (snap["realized_pnl"], snap["pnl_status"], snap["expiry_unconfirmed"]) == (
        -60.0, "provisional", True)
    assert snap["positions"] == []


def test_the_strategies_net_day_total_is_marked_provisional():
    """The Strategies tab's NET day P&L (directory totals) sums the strategies' session
    P&L; while one of them is provisional, so is the total."""
    def row(pnl, **session):
        return {"ready": True, "archived": False, "sizing": None,
                "controls": {"running": True}, "holdings": {"open_legs": 0},
                "session": {"realized_pnl": pnl, **session}}
    held = strategy_directory.totals([row(-75.08, pnl_status="provisional"), row(12.0)])
    assert (held["session_realized_pnl"], held["session_pnl_status"]) == (-63.08, "provisional")
    plain = strategy_directory.totals([row(-75.08), row(12.0)])
    assert "session_pnl_status" not in plain
