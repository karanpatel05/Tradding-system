"""ADR-0022 (QQQ always holds to expiry), PR A: one case per row of
docs/qqq-hold-to-expiry-table.md (H1-H20), driven through the runner with
hold_to_expiry on. The put spread is 650/649 (short/long); the 15:59 close is set
through day_bars(afternoon_px=...)."""
import asyncio
from datetime import date, datetime, time, timedelta

import httpx
import pytest
import pytest_asyncio

from app.strategies.qqq_credit_spread import expiry as qexpiry
from app.strategies.qqq_credit_spread import logic as L
from app.strategies.qqq_credit_spread.runner import WATCH_LEAD
from tests.test_qqq_spread_runner import (DAY, KEY, LONG, PLAN, SHORT, FakeBroker, FakeClock,
                                          FakeFeed, day_bars, make, run_until, store)
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)

ET = PLAN.entry.tzinfo
OTM, ITM, BETWEEN = 652.0, 648.0, 649.5


def at(h, m, s=0):
    return datetime.combine(DAY, time(h, m, s), ET)


async def _held(px=OTM, qty=1, fees=0.0):
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars(afternoon_px=px))
    broker = FakeBroker(feed)
    r = make(clock, feed, broker, max_contracts=qty, fees_per_contract=fees, hold_to_expiry=True)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "open" and sess["data"]["open_qty"] == qty
    return clock, feed, broker, r


def _closes(broker):
    return [o for o in broker.submits if not o["opening"]]


async def _to_close(r, clock):
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    return await store.get_session(KEY, DAY)


# H1, H2 ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_h1_no_close_order_and_no_15_50_step():
    clock, feed, broker, r = await _held()
    sess = await _to_close(r, clock)
    assert _closes(broker) == []
    assert "final_close" not in sess["data"] and "last_resort" not in sess["data"]


@pytest.mark.asyncio
async def test_h1_the_hold_sleeps_to_the_watch_start_not_15_50():
    clock, feed, broker, r = await _held()
    await r.step()                                   # the holding step
    assert PLAN.close - WATCH_LEAD == at(15, 44)
    assert at(15, 44) <= clock.now() < at(15, 45)    # woke for the watch, not at 15:50


@pytest.mark.asyncio
async def test_h2_the_watch_pass_alerts_pins_and_is_quiet_on_an_outage():
    clock, feed, broker, r = await _held(px=BETWEEN)
    feed.spot_price = BETWEEN
    await run_until(r, clock, at(15, 50), max_steps=4000)
    broker.transient_fails = 10**6                      # a 4-minute Alpaca outage
    await run_until(r, clock, at(15, 54), max_steps=4000)
    broker.transient_fails = 0
    await run_until(r, clock, PLAN.close - timedelta(seconds=5), max_steps=4000)
    pins = [m for m in r.alerts if "PIN RISK" in m]
    assert len(pins) == 2                                         # 15:55 and 15:59
    assert len([m for m in r.alerts if "cannot reach Alpaca" in m]) == 1
    assert _closes(broker) == []


# H3, H4, H5: Alpaca's own liquidation -----------------------------------------------------
@pytest.mark.asyncio
async def test_h3_a_full_liquidation_is_closed_the_same_day_without_a_false_alert():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=0)
    sess = await _to_close(r, clock)
    assert sess["status"] == "closed" and sess["realized_pnl"] == pytest.approx(25.0 - 8.0)
    assert not any("still open after the close" in m for m in r.alerts)
    assert _closes(broker) == []


@pytest.mark.asyncio
async def test_h4_a_partial_liquidation_books_its_part_and_holds_the_rest():
    clock, feed, broker, r = await _held(qty=2)
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=1)
    sess = await _to_close(r, clock)
    assert sess["data"]["broker_liquidation"]["qty"] == 1
    assert sess["status"] == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == "otm"
    assert sess["data"]["open_qty"] == 1
    # base = the liquidated spread (+17), plus the held one expiring worthless (+25)
    assert sess["realized_pnl"] == pytest.approx(17.0 + 25.0)
    # PM: the reason says how many Alpaca liquidated (12-21 omitted the 61 of 64)
    assert sess["reason"] == ("Alpaca liquidated 1 of 2 at 0.08; 1 held to expiry: both legs "
                              "out of the money at the close - expected to expire worthless "
                              "(provisional)")
    assert sess["data"]["held_to_expiry"]["reason"] == sess["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("px,shares", [(OTM, False), (ITM, True)])
async def test_h5_a_short_only_close_is_a_normal_outcome_unless_the_long_is_itm(px, shares):
    clock, feed, broker, r = await _held(px=px)
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.net = {SHORT: 0, LONG: 1}                     # Alpaca bought the short back
    sess = await _to_close(r, clock)
    assert sess["status"] == "expiry_pending"
    assert "short leg closed by Alpaca" in sess["reason"]
    assert qexpiry.eligible(sess, PLAN.close + timedelta(minutes=10))   # the reconciler books it
    assert not any("still open after the close" in m for m in r.alerts)
    assert any("may be exercised into shares" in m and "check Alpaca before you buy or sell any" in m
               for m in r.alerts) is shares                 # an exercised long put: short shares
    assert sess["data"]["held_to_expiry"]["kind"] == ("pin" if shares else "one_leg")


# H6-H10: the 16:04 classification ---------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("px,kind,pnl", [
    (OTM, "otm", 25.0),           # H6: credit kept
    (ITM, "itm", -75.0),          # H7: max loss
    (BETWEEN, "pin", None),       # H8: between the strikes
    (650.10, "pin", None),        # H9: within the band of the short strike
    (648.90, "pin", None),        # H9: within the band of the long strike
    (650.20, "otm", 25.0),        # H9: just outside the band
])
async def test_h6_h9_the_day_is_classified_from_the_15_59_close(px, kind, pnl):
    clock, feed, broker, r = await _held(px=px)
    feed.spot_price = 700.0                               # after hours: never used
    sess = await _to_close(r, clock)
    held = sess["data"]["held_to_expiry"]
    assert sess["status"] == "expiry_pending" and held["kind"] == kind
    assert held["close_price"] == pytest.approx(px) and held["price_source"] == "the 15:59 close"
    assert sess["realized_pnl"] == (pytest.approx(pnl) if pnl is not None else None)
    assert held["expected_pnl"] == (pytest.approx(pnl) if pnl is not None else None)
    assert ("provisional_pnl" in sess["data"]) is (pnl is not None)
    if kind == "pin":
        assert any("PIN at the close" in m and "check Alpaca before you buy or sell any" in m and "XSP" in m
                   for m in r.alerts)
    assert _closes(broker) == []


@pytest.mark.asyncio
async def test_h6_the_otm_provisional_matches_the_reconciler_fees():
    """With ADR-0012 fees the OTM provisional figure is credit less the settlement fee
    estimate the reconciler books for a worthless expiry (row_fee, no new fill)."""
    from app.strategies.qqq_credit_spread import store as qstore
    clock, feed, broker, r = await _held(fees=0.04)
    sess = await _to_close(r, clock)
    d = sess["data"]
    figure = await qstore.provisional_expiry(d["trade_ids"], d.get("leg_quantity"), 1.0,
                                              0.04, "otm")
    assert sess["realized_pnl"] == pytest.approx(figure)
    assert figure < 25.0


@pytest.mark.asyncio
@pytest.mark.parametrize("spot,kind,source", [(OTM, "otm", "spot (fallback)"),
                                              (None, "pin", "none")])
async def test_h10_a_missing_15_59_bar_falls_back_to_spot_then_to_a_pin(spot, kind, source):
    clock, feed, broker, r = await _held()
    cut = int((PLAN.close - timedelta(minutes=1)).timestamp() * 1000)
    feed.bars = [b for b in feed.bars if b["time"] != cut]
    feed.spot_price = spot
    sess = await _to_close(r, clock)                     # 16:06: still retrying the bar
    assert sess["status"] == "open" and not sess["data"].get("after_close_alerted")
    await run_until(r, clock, PLAN.close + timedelta(minutes=12), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    held = sess["data"]["held_to_expiry"]
    assert held["kind"] == kind and held["price_source"] == source
    assert any("no 15:59 bar" in j for j in r.journal)
    if spot is None:
        assert "moneyness unknown" in sess["reason"]


@pytest.mark.asyncio
async def test_h10_a_late_15_59_bar_is_used_not_spot():
    """CODE REVIEWER #2: the bar read retries; a bar that arrives at 16:06 decides
    (an ITM day is never classified from an after-hours spot as OTM)."""
    clock, feed, broker, r = await _held(px=ITM)
    cut = int((PLAN.close - timedelta(minutes=1)).timestamp() * 1000)
    bar = next(b for b in feed.bars if b["time"] == cut)
    feed.bars = [b for b in feed.bars if b["time"] != cut]
    feed.spot_price = OTM                                  # after hours: misleading
    await run_until(r, clock, PLAN.close + timedelta(minutes=6), max_steps=8000)
    feed.bars.append(bar)
    await run_until(r, clock, PLAN.close + timedelta(minutes=12), max_steps=8000)
    held = (await store.get_session(KEY, DAY))["data"]["held_to_expiry"]
    assert held["kind"] == "itm" and held["price_source"] == "the 15:59 close"


# H11, H12 ---------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("late_fill", [False, True])
async def test_h11_contracts_already_dropped(late_fill):
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (0, 0)                     # Alpaca no longer lists the contracts
    if late_fill:                               # but liquidated them at 15:58 (late)
        broker.broker_fills = {
            SHORT: {"qty": 1, "price": 0.14, "filled_at": "2026-11-23T20:58:00Z",
                    "order_ids": ["liq"]},
            LONG: {"qty": -1, "price": 0.06, "filled_at": "2026-11-23T20:58:00Z",
                   "order_ids": ["liq"]}}
    sess = await _to_close(r, clock)
    if late_fill:
        assert sess["status"] == "closed" and sess["data"]["broker_liquidation"]["qty"] == 1
    else:
        assert sess["status"] == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == "otm"


@pytest.mark.asyncio
async def test_h11_an_old_liquidation_fill_before_the_watch_is_not_a_late_close():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (0, 0)
    broker.broker_fills = {SHORT: {"qty": 1, "price": 0.14, "filled_at": "2026-11-23T19:00:00Z",
                                   "order_ids": ["old"]},
                           LONG: {"qty": -1, "price": 0.06, "filled_at": "2026-11-23T19:00:00Z",
                                  "order_ids": ["old"]}}
    sess = await _to_close(r, clock)
    assert sess["status"] == "expiry_pending" and not sess["data"].get("broker_liquidation")


@pytest.mark.asyncio
async def test_h12_any_other_mismatch_keeps_the_error_path():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (1, 0)                     # the long sold outside the app
    sess = await _to_close(r, clock)
    assert sess["status"] == "error" and sess["reason"] == "position still open after the close"
    assert any("still open after the close" in m for m in r.alerts)


# H13, H14, H15 ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_h13_pause_holds_through_the_classification_with_no_close():
    clock, feed, broker, r = await _held()
    await asyncio.wait_for(r.run_forever(manage_only=True), 60)
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "expiry_pending" and _closes(broker) == []
    assert clock.now() >= PLAN.close + timedelta(minutes=4)
    assert await store.has_unfinished(KEY) is False


@pytest.mark.asyncio
async def test_h14_a_restart_during_the_watch_resumes_it():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(15, 47), max_steps=4000)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    sess = await _to_close(r2, clock)
    assert sess["status"] == "expiry_pending" and _closes(broker) == []


@pytest.mark.asyncio
async def test_h14_a_restart_after_16_04_classifies_once():
    clock, feed, broker, r = await _held()
    clock.t = PLAN.close + timedelta(minutes=30)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    await r2.startup()
    await r2.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == "otm"
    n = len(r2.alerts)
    await r2._after_close(r2.plan(DAY))
    assert len(r2.alerts) == n                                       # once only


@pytest.mark.asyncio
async def test_h14_a_next_day_restart_keeps_the_stale_path():
    clock, feed, broker, r = await _held()
    clock.t = PLAN.entry + timedelta(days=1)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    await r2.startup()
    sess = await store.get_session(KEY, DAY)
    assert sess["status"] == "error" and "legs still held" in sess["reason"]


@pytest.mark.asyncio
async def test_h15_a_half_day_watches_from_12_44_and_reads_the_12_59_bar():
    half = date(2026, 11, 27)
    plan = L.session_plan(half)
    assert plan.close.hour == 13
    assert plan.close - WATCH_LEAD == datetime.combine(half, time(12, 44), ET)
    clock = FakeClock(plan.close + timedelta(minutes=4))
    t = plan.close - timedelta(minutes=1)
    feed = FakeFeed(clock, [{"time": int(t.timestamp() * 1000), "open": 1, "high": 1, "low": 1,
                             "close": 655.5, "volume": 1.0}])
    r = make(clock, feed, FakeBroker(feed), hold_to_expiry=True)
    assert await r._close_price_at(plan) == (655.5, "the 12:59 close")


# H16, setting -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_h16_with_the_setting_off_the_15_50_close_runs_as_before():
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)                         # hold_to_expiry False
    await run_until(r, clock, PLAN.close + timedelta(minutes=1), max_steps=8000)
    assert _closes(broker) and (await store.get_session(KEY, DAY))["status"] == "closed"


def test_the_setting_defaults_on_in_production_and_off_in_the_dataclass(monkeypatch):
    from app.config import get_settings
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    assert QqqSpreadParams().hold_to_expiry is False
    assert QqqSpreadParams.from_settings().hold_to_expiry is True
    monkeypatch.setattr(get_settings(), "qqq_spread_hold_to_expiry", False)
    assert QqqSpreadParams.from_settings().hold_to_expiry is False
    assert QqqSpreadParams(pin_band=1.5).validate() == ["pin_band must be between 0 and 1"]


# H17, H18 ---------------------------------------------------------------------------------
async def _shares_open_day(day=date(2026, 11, 20), shares=-100, key=KEY):
    sess = await store.create_session(key, day, status="shares_open")
    sess["data"]["expiry"] = {"shares": shares, "booked_at": "2026-11-21T14:00:00+00:00"}
    await store.save(sess)
    return sess


@pytest.mark.asyncio
async def test_h17_the_next_entry_alerts_once_and_enters_as_usual():
    await _shares_open_day()
    clock, feed, broker, r = await _held()
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["shares_alerted"] is True
    assert len([m for m in r.alerts if "shares are still open" in m and "Check Alpaca before" in m]) == 1
    assert [o for o in broker.submits if o["opening"]]                 # entered anyway


@pytest_asyncio.fixture
async def real_key_rows():
    """The reconciler and the banner read the real strategy key: clean its rows."""
    from sqlalchemy import delete
    from app.db.base import session_scope
    from app.db.models import QqqSpreadSession

    async def wipe():
        async with session_scope() as s:
            await s.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == qexpiry.KEY))
    await wipe()
    yield
    await wipe()


@pytest.mark.asyncio
async def test_h18_one_morning_alert_per_day_and_the_banner_source(monkeypatch, real_key_rows):
    sent = []

    async def capture(kind, msg, data=None):
        sent.append(msg)
    monkeypatch.setattr("app.services.alerts.send_alert", capture)
    await _shares_open_day(key=qexpiry.KEY)
    morning = datetime.combine(date(2026, 11, 24), time(9, 5), ET)
    await qexpiry.alert_open_shares(morning)
    await qexpiry.alert_open_shares(morning + timedelta(minutes=5))           # same day
    await qexpiry.alert_open_shares(datetime.combine(date(2026, 11, 24), time(8, 0), ET))
    assert len(sent) == 1 and "-100 QQQ shares" in sent[0] and "XSP" in sent[0]
    await qexpiry.alert_open_shares(morning + timedelta(days=1))              # next day
    assert len(sent) == 2
    banner = await qexpiry.delivered_shares()
    assert banner == [{"symbol": "QQQ", "quantity": -100, "since": "2026-11-20",
                       "session_date": "2026-11-20", "strategy_key": qexpiry.KEY,
                       "message": banner[0]["message"], "advice": banner[0]["advice"]}]
    assert banner[0]["advice"] in banner[0]["message"]


@pytest.mark.asyncio
async def test_h18_the_strategies_list_carries_the_banner_notice(real_key_rows):
    from app.routers import strategies as routes
    await _shares_open_day(key=qexpiry.KEY)
    out = await routes.list_all()
    notice = [n for n in out["notices"] if n["kind"] == "delivered_shares"]
    assert len(notice) == 1 and notice[0]["level"] == "warn" and "XSP" in notice[0]["text"]
    assert notice[0]["data"]["lots"][0]["quantity"] == -100


# H19, H20 ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_h19_an_after_close_check_failing_past_midnight_is_retried_next_morning():
    """CODE REVIEWER's follow-up: an entering day whose after-close check fails up to
    midnight is settled by the running worker the next morning, not left entering."""
    clock = FakeClock(PLAN.close + timedelta(minutes=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    sess = await store.create_session(KEY, DAY, status="entering")
    sess["data"].update(signal={"short_symbol": SHORT, "long_symbol": LONG, "right": "P",
                                "short_strike": 650.0, "long_strike": 649.0},
                        quantity=1, limit_credit=0.22, unsettled=[])
    await store.save(sess)
    r = make(clock, feed, broker, hold_to_expiry=True)
    real = broker.working_orders

    async def down(symbols):
        if clock.now() < PLAN.close + timedelta(hours=9):          # until ~01:00 ET
            raise httpx.ConnectTimeout("Alpaca connect timed out")
        return await real(symbols)
    broker.working_orders = down
    r._stale_checked = DAY
    for _ in range(4000):
        if clock.now() >= PLAN.entry + timedelta(days=1):
            break
        await r.step()
    assert (await store.get_session(KEY, DAY))["status"] == "skipped"


@pytest.mark.asyncio
async def test_h20_d03_d04_a_settled_entry_block_is_dropped_and_saved_in_one_pass():
    """D03/D04 (the setting OFF, #154's I7 exception): in ONE pass the block naming a
    settled entry order is dropped, saved, and the close runs in that same pass."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    oid = sess["data"]["entry_order"]["order_ids"][0]
    sess["data"]["close_blocked"] = {"id": oid}
    await store.save(sess)
    clock.t = PLAN.final_close
    await r.step()
    sess = await store.get_session(KEY, DAY)
    assert "close_blocked" not in sess["data"]                        # D03: saved
    assert _closes(broker)                                            # D04: same pass


@pytest.mark.asyncio
async def test_h20_d06_an_entry_owned_block_still_classifies_at_16_04():
    """D06 (the setting OFF): while an entry order holds the close, the 16:04 after-close
    step runs at 16:04 (not only at 16:05)."""
    clock = FakeClock(PLAN.entry + timedelta(seconds=5))
    feed = FakeFeed(clock, day_bars())
    broker = FakeBroker(feed)
    r = make(clock, feed, broker)
    await run_until(r, clock, PLAN.final_close - timedelta(seconds=1), max_steps=8000)
    sess = await store.get_session(KEY, DAY)
    sess["data"]["unsettled"] = [{"id": "e9", "ref": None, "side": "entry"}]
    sess["data"]["close_blocked"] = {"id": "e9"}
    await store.save(sess)
    real = broker.cancel_confirmed

    async def sticky(oid, wait=6.0, step=0.25):
        if oid == "e9":
            return {"id": "e9", "status": "pending_cancel", "filled_qty": "0"}
        return await real(oid, wait, step)
    broker.cancel_confirmed = sticky
    broker.orders["e9"] = {"id": "e9", "status": "new", "qty": 1, "price": .2, "opening": True,
                           "s": SHORT, "l": LONG, "filled_qty": "0", "legs": []}
    await run_until(r, clock, PLAN.close + timedelta(minutes=4, seconds=40), max_steps=8000)
    assert (await store.get_session(KEY, DAY))["data"].get("after_close_alerted")


@pytest.mark.asyncio
async def test_h18_no_notice_when_flat_and_a_failing_strategy_adds_nothing(real_key_rows, monkeypatch):
    from app.routers import strategies as routes
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    assert (await routes.list_all())["notices"] == []

    async def boom(self):
        raise RuntimeError("db down")
    monkeypatch.setattr(QqqCreditSpreadStrategy, "notices", boom)
    assert (await routes.list_all())["notices"] == []


# --- the adversarial review of 7002b81 ---------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [1, 3])
async def test_rev_a_read_failure_at_16_04_is_retried_never_an_error(fails):
    """One (or a few) failed Alpaca reads at the 16:04 step: retried with a back-off and
    classified once they read - never 'still open after the close' (H2, H6)."""
    clock, feed, broker, r = await _held()
    await run_until(r, clock, PLAN.close + timedelta(minutes=4), max_steps=4000)
    broker.transient_fails = fails
    sess = await _to_close(r, clock)
    assert sess["status"] == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == "otm"
    assert not any("still open after the close" in m for m in r.alerts)
    assert not any("cannot reach Alpaca" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_rev_a_one_read_blip_after_the_bell_stays_quiet():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.transient_fails = 1
    sess = await _to_close(r, clock)
    assert sess["status"] == "expiry_pending"
    assert not any("cannot reach Alpaca" in m for m in r.alerts)


@pytest.mark.asyncio
async def test_rev_a_a_long_outage_while_holding_alerts_once_with_hold_wording():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(15, 50), max_steps=4000)
    broker.transient_fails = 10**6
    await run_until(r, clock, at(15, 58), max_steps=4000)
    new = [m for m in r.alerts if "cannot reach Alpaca" in m]
    assert len(new) == 1 and "holding" in new[0] and "close is unconfirmed" not in new[0]


@pytest.mark.asyncio
async def test_rev_a_a_partial_late_broker_close_classifies_the_rest():
    """§10D with qty 2: the account is flat, Alpaca's fills explain 1 lot - it is booked,
    and the remaining lot is still classified (never left 'open' overnight)."""
    clock, feed, broker, r = await _held(qty=2)
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (0, 0)
    broker.broker_fills = {
        SHORT: {"qty": 1, "price": 0.14, "filled_at": "2026-11-23T20:58:00Z", "order_ids": ["liq"]},
        LONG: {"qty": -1, "price": 0.06, "filled_at": "2026-11-23T20:58:00Z", "order_ids": ["liq"]}}
    sess = await _to_close(r, clock)
    assert sess["data"]["broker_liquidation"]["qty"] == 1
    assert sess["status"] == "expiry_pending" and sess["data"]["open_qty"] == 1
    assert sess["data"]["held_to_expiry"]["kind"] == "otm"


@pytest.mark.asyncio
async def test_rev_a_unreadable_liquidation_fills_are_retried_not_ignored():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (0, 0)
    real = broker.broker_expiration_fills
    calls = {"n": 0}

    async def flaky(symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectTimeout("activities timed out")
        return await real(symbols)
    broker.broker_expiration_fills = flaky
    broker.broker_fills = {
        SHORT: {"qty": 1, "price": 0.14, "filled_at": "2026-11-23T20:58:00Z", "order_ids": ["liq"]},
        LONG: {"qty": -1, "price": 0.06, "filled_at": "2026-11-23T20:58:00Z", "order_ids": ["liq"]}}
    sess = await _to_close(r, clock)
    assert calls["n"] >= 2
    assert sess["status"] == "closed" and sess["data"]["broker_liquidation"]["qty"] == 1


@pytest.mark.asyncio
async def test_rev_a_expected_pnl_is_the_provisional_figure_on_a_partial_day():
    clock, feed, broker, r = await _held(qty=2)
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.liquidate(qty=1, short_px=0.14, long_px=0.06, remaining=1)
    sess = await _to_close(r, clock)
    assert sess["data"]["held_to_expiry"]["expected_pnl"] == pytest.approx(sess["realized_pnl"])


@pytest.mark.asyncio
async def test_rev_a_a_one_leg_day_with_an_itm_long_says_so_in_its_reason():
    clock, feed, broker, r = await _held(px=ITM)
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.net = {SHORT: 0, LONG: 1}
    sess = await _to_close(r, clock)
    assert sess["data"]["held_to_expiry"]["kind"] == "pin"
    assert "may be exercised into shares" in sess["reason"]


def test_rev_a_the_schedule_and_the_card_follow_the_setting():
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    on = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=True))
    off = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=False))
    assert [(x["kind"], x["label"]) for x in on.schedule(DAY)] == [
        ("entry", "Sell the first-hour spread"), ("exit", "Holds to expiry")]
    assert [x["kind"] for x in off.schedule(DAY)] == ["entry", "exit", "deadline"]
    assert "held to expiry" in on.description and "15:50" in off.description
    assert on.exit_logic.startswith("Held to expiry at 16:00") and "15:50" in off.exit_logic


@pytest.mark.asyncio
async def test_rev_a_the_risk_rule_follows_the_setting(monkeypatch):
    from app.services import fund_allocation as fa
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy

    async def preview(key, day):
        return {"amount": 10000.0, "basis": "test", "percent": 10, "equity": 100000.0}
    monkeypatch.setattr(fa, "preview_sizing", preview)
    on = await QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=True)).risk_view()
    off = await QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=False)).risk_view()
    assert "held to expiry" in on["daily_loss_rule"] and "15:55" not in on["daily_loss_rule"]
    assert "15:55" in off["daily_loss_rule"]


# --- CODE REVIEWER on #161 (8776035) -------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("qty,liquidated", [(1, 1), (2, 1)])
async def test_rev_b1_a_liquidation_the_watch_missed_is_booked_at_16_04(qty, liquidated):
    """#1: the worker is down 15:40-16:30 while Alpaca liquidates (the ledger already
    counts it): the 16:30 step books it at Alpaca's prices - closed, or the rest
    classified - never 'still open after the close'."""
    clock, feed, broker, r = await _held(qty=qty)
    await run_until(r, clock, at(15, 40), max_steps=4000)
    broker.liquidate(qty=liquidated, short_px=0.14, long_px=0.06, remaining=qty - liquidated)
    clock.t = PLAN.close + timedelta(minutes=30)
    r2 = make(clock, feed, broker, max_contracts=qty, hold_to_expiry=True)
    await r2.startup()
    await r2.step()
    sess = await store.get_session(KEY, DAY)
    assert sess["data"]["broker_liquidation"]["qty"] == liquidated
    assert sess["status"] == ("closed" if qty == liquidated else "expiry_pending")
    assert not any("still open after the close" in m for m in r2.alerts)


@pytest.mark.asyncio
async def test_rev_b7_h15_a_half_day_end_to_end(monkeypatch):
    """#7 (H15): a 13:00 half day - watch from 12:44, the 12:59 bar, classified at 13:04,
    no close order."""
    from collections import defaultdict
    half = date(2026, 11, 27)
    plan = L.session_plan(half)
    clock = FakeClock(plan.entry + timedelta(seconds=5))
    bars, px, t = [], 648.40, plan.open
    while t < plan.close:
        nxt = px + 2.2 / 59 if t < plan.entry else 652.0
        bars.append({"time": int(t.timestamp() * 1000), "open": px, "high": max(px, nxt) + .05,
                     "low": min(px, nxt) - .05, "close": nxt, "volume": 50_000.0})
        px, t = nxt, t + timedelta(minutes=1)

    class AnyFeed(FakeFeed):
        async def option_quotes(self, occs, expiry, max_age=30):
            q = [{"bid": .44, "ask": .48, "mid": .46}, {"bid": .20, "ask": .22, "mid": .21}]
            return {o: dict(q[i % 2]) for i, o in enumerate(occs)}
    feed = AnyFeed(clock, bars)

    class ByStrike(dict):                       # the half day's own option symbols
        def __missing__(self, occ):
            return ({"bid": .44, "ask": .48, "mid": .46} if "00650000" in occ
                    else {"bid": .20, "ask": .22, "mid": .21})
    feed.quotes = ByStrike()
    broker = FakeBroker(feed)
    broker.net = defaultdict(int)
    r = make(clock, feed, broker, hold_to_expiry=True)
    await run_until(r, clock, plan.entry + timedelta(minutes=11), max_steps=4000)
    sess = await store.get_session(KEY, half)
    assert sess["status"] == "open"
    await r.step()
    assert datetime.combine(half, time(12, 44), ET) <= clock.now() < datetime.combine(half, time(12, 45), ET)
    await run_until(r, clock, plan.close + timedelta(minutes=6), max_steps=8000)
    sess = await store.get_session(KEY, half)
    assert sess["status"] == "expiry_pending"
    assert sess["data"]["held_to_expiry"]["price_source"] == "the 12:59 close"
    assert not [o for o in broker.submits if not o["opening"]]


@pytest.mark.asyncio
async def test_rev_b7_h13_pause_through_the_strategy_ends_stopped(monkeypatch):
    """#7 (H13): Pause -> 'exiting' -> manage_existing holds to the classification and
    the strategy ends 'stopped', with no close order."""
    from app.db.base import session_scope
    from app.db.models import StrategyState
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    clock, feed, broker, r = await _held()
    async with session_scope() as s:
        row = await s.get(StrategyState, KEY)
        if row is None:
            s.add(StrategyState(key=KEY, name="QQQ", status="exiting"))
        else:
            row.status = "exiting"
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    monkeypatch.setattr(strat, "build_runner", lambda: r)
    await asyncio.wait_for(strat.manage_existing(), 60)
    async with session_scope() as s:
        assert (await s.get(StrategyState, KEY)).status == "stopped"
    assert (await store.get_session(KEY, DAY))["status"] == "expiry_pending"
    assert _closes(broker) == []


@pytest.mark.asyncio
async def test_rev_b7_m16_a_late_liquidation_fill_without_a_price_goes_to_booking_by_hand():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, at(16, 1), max_steps=4000)
    broker.account = (0, 0)
    broker.broker_fills = ValueError("fill without a price")
    sess = await _to_close(r, clock)
    assert sess["status"] == "error" and "by hand" in sess["reason"]
    assert "provisional_pnl" not in sess["data"]


@pytest.mark.asyncio
async def test_rev_b7_m12_the_exact_15_59_bar_is_used_even_if_a_16_00_bar_comes_back():
    """The real candle read is end-inclusive: a 16:00 bar may come back too; only the
    bar that STARTS at 15:59 decides."""
    class Inclusive(FakeFeed):
        async def minute_bars(self, start, end):
            lo, hi = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
            now = int(self.clock.now().timestamp() * 1000)
            return [b for b in self.bars if lo <= b["time"] <= hi and b["time"] + 60_000 <= now]
    clock, feed, broker, r = await _held(px=ITM)
    feed.__class__ = Inclusive
    close = int(PLAN.close.timestamp() * 1000)
    feed.bars.append({"time": close, "open": OTM, "high": OTM, "low": OTM, "close": OTM,
                      "volume": 1.0})
    sess = await _to_close(r, clock)
    assert sess["data"]["held_to_expiry"]["kind"] == "itm"


@pytest.mark.asyncio
async def test_rev_b7_m08_m10_the_long_leg_moneyness_for_puts_and_calls():
    clock, feed, broker, r = await _held()
    sess = await store.get_session(KEY, DAY)                    # puts: long 649
    assert r._long_itm(sess, 648.0) and r._long_itm(sess, 649.10)      # ITM / within the band
    assert not r._long_itm(sess, 649.20)
    assert r._long_itm(sess, None)                              # unknown: assume exercised
    sess["data"]["signal"].update(right="C", short_strike=650.0, long_strike=651.0)
    assert r._long_itm(sess, 652.0) and r._long_itm(sess, 650.90)
    assert not r._long_itm(sess, 650.80)
    k = r._hold_kind
    assert k(sess, 649.0) == "otm" and k(sess, 652.0) == "itm" and k(sess, 650.5) == "pin"
    assert k(sess, 649.85) == "pin" and k(sess, 649.84) == "otm" and k(sess, 651.16) == "itm"


@pytest.mark.asyncio
async def test_rev_b7_m35_a_failing_shares_read_never_blocks_the_entry(monkeypatch):
    async def boom(key):
        raise RuntimeError("db down")
    monkeypatch.setattr(store, "shares_open_sessions", boom)
    clock, feed, broker, r = await _held()
    assert [o for o in broker.submits if o["opening"]]


@pytest.mark.asyncio
async def test_rev_b7_m40_m43_the_morning_alert_from_09_00_via_the_reconciler_pass(
        monkeypatch, real_key_rows):
    sent = []

    async def capture(kind, msg, data=None):
        sent.append(msg)
    monkeypatch.setattr("app.services.alerts.send_alert", capture)
    await _shares_open_day(key=qexpiry.KEY)
    day = date(2026, 11, 24)
    await qexpiry.reconcile_pending_qqq_expiries(now=datetime.combine(day, time(8, 59), ET))
    assert sent == []
    await qexpiry.reconcile_pending_qqq_expiries(now=datetime.combine(day, time(9, 0), ET))
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_rev_b3_the_banner_shows_a_pin_day_from_16_04(real_key_rows):
    """#3: a pin day is expiry_pending until the morning booking - the banner already
    says shares may be delivered (puts: +100 x qty)."""
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    sess = await store.create_session(qexpiry.KEY, date(2026, 11, 20), status="expiry_pending")
    sess["data"].update(signal={"right": "P"}, held_to_expiry={"kind": "pin",
                                                               "expected_shares": 200})
    await store.save(sess)
    lots = await qexpiry.delivered_shares()
    assert lots[0]["quantity"] == 200 and lots[0]["expected"] is True
    notice = await QqqCreditSpreadStrategy().notices()
    assert "may be delivered" in notice[0]["text"] and "XSP" in notice[0]["text"]


@pytest.mark.asyncio
async def test_rev_b3_a_pin_day_records_its_expected_shares():
    clock, feed, broker, r = await _held(px=BETWEEN, qty=2)
    sess = await _to_close(r, clock)
    assert sess["data"]["held_to_expiry"]["expected_shares"] == 200      # puts: long shares


@pytest.mark.asyncio
async def test_rev_b5_a_failing_earlier_day_recheck_backs_off(monkeypatch):
    calls = {"n": 0}

    async def boom(key, d):
        calls["n"] += 1
        raise RuntimeError("db down")
    clock, feed, broker, r = await _held()
    monkeypatch.setattr(store, "unresolved_before", boom)
    r._stale_checked = None
    for _ in range(40):
        await r.step()
    assert calls["n"] <= 3


# --- KH2: the one-shot 16:04 classification for the kill path ------------------------------
@pytest.mark.asyncio
async def test_kh2_classify_once_for_a_stopped_worker():
    """The kill switch (16:00-16:04) stops the worker; BACKEND's kill path schedules one
    call at 16:04. It never sleeps to retry: 'too_early', 'retry', then the status."""
    clock, feed, broker, r = await _held()
    clock.t = PLAN.close + timedelta(minutes=2)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    assert await r2.classify_once(DAY) == "too_early"
    clock.t = PLAN.close + timedelta(minutes=4)
    broker.transient_fails = 1
    before = clock.now()
    assert await r2.classify_once(DAY) == "retry"
    assert clock.now() == before                                   # no retry sleep
    assert await r2.classify_once(DAY) == "expiry_pending"
    assert await r2.classify_once(DAY) == "expiry_pending"         # idempotent
    assert len([m for m in r2.alerts if "held to expiry" in m]) == 1


@pytest.mark.asyncio
async def test_kh2_classify_once_waits_for_a_missing_15_59_bar():
    clock, feed, broker, r = await _held()
    cut = int((PLAN.close - timedelta(minutes=1)).timestamp() * 1000)
    feed.bars = [b for b in feed.bars if b["time"] != cut]
    clock.t = PLAN.close + timedelta(minutes=4, seconds=30)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    assert await r2.classify_once(DAY) == "retry"
    clock.t = PLAN.close + timedelta(minutes=11)                  # past the bar retry
    assert await r2.classify_once(DAY) == "expiry_pending"


@pytest.mark.asyncio
async def test_kh2_the_strategy_entry_point(monkeypatch):
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    clock, feed, broker, r = await _held()
    clock.t = PLAN.close + timedelta(minutes=4)
    strat = QqqCreditSpreadStrategy()
    strat.key = KEY
    monkeypatch.setattr(strat, "build_runner", lambda: make(clock, feed, broker,
                                                            hold_to_expiry=True))
    assert await strat.classify_held_day(DAY) == "expiry_pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("px,kind", [(BETWEEN, "pin"), (OTM, "otm")])
async def test_kh2_a_kill_at_16_02_still_classifies_the_day_that_evening(monkeypatch, px, kind):
    """KH2 end to end: the kill switch stops the worker at 16:02; the kill handler's
    scheduled one-shot classifies the day at 16:04 - a pin alert and the banner source
    (expected shares) on a pin day, a provisional figure on an OTM day."""
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    clock, feed, broker, r = await _held(px=px)
    clock.t = PLAN.close + timedelta(minutes=2)                     # the kill, 16:02
    runner = make(clock, feed, broker, hold_to_expiry=True)
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=True))
    strat.key = KEY
    monkeypatch.setattr(strat, "build_runner", lambda: runner)

    async def fake_sleep(seconds):
        clock.t += timedelta(seconds=seconds)
    res = await strat.classify_after_kill(clock.now(), sleep=fake_sleep)
    sess = await store.get_session(KEY, DAY)
    assert res == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == kind
    assert clock.now() <= PLAN.close + timedelta(minutes=5)          # that evening, at once
    if kind == "pin":
        assert any("PIN at the close" in m for m in runner.alerts)
        assert [x["session_date"] for x in await store.held_pin_sessions(KEY)] == [DAY]
    else:
        assert sess["realized_pnl"] == pytest.approx(25.0)


@pytest.mark.asyncio
async def test_kh2_before_the_bell_or_with_hold_off_nothing_runs():
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=True))
    assert await strat.classify_after_kill(PLAN.close - timedelta(minutes=1)) is None
    off = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=False))
    assert await off.classify_after_kill(PLAN.close + timedelta(minutes=2)) is None


# --- KH2 through the kill endpoint (CODE REVIEWER on b8aa497) ------------------------------
def _patch_kill(monkeypatch, *, kill_seconds=0.0, clock=None):
    from app.routers import dashboard
    from app.strategies.qqq_credit_spread import expiry

    class Report:
        fully_flat = flatten_ok = True
        flatten_error = None

        def to_dict(self):
            return {"fully_flat": True}

    async def kill_all(flatten=None):
        if clock is not None:
            clock.t += timedelta(seconds=kill_seconds)          # a slow kill_all
        return Report()

    async def none(*a, **k):
        return None

    async def held(**k):
        return {}

    async def closed(**k):
        return 0
    monkeypatch.setattr(dashboard.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dashboard, "_end_entry_waits", none)
    monkeypatch.setattr(dashboard, "_index_legs_still_held", held)
    monkeypatch.setattr(dashboard, "_mark_strategies_stopped", lambda: none())
    monkeypatch.setattr(dashboard, "close_open_trades", closed)
    monkeypatch.setattr(expiry, "book_kill_share_sales", none)
    return dashboard


async def _kill_setup(monkeypatch, px, pressed, *, hold=True):
    from app.strategies import registry
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    clock, feed, broker, r = await _held(px=px)
    clock.t = pressed
    runners = []

    def build():
        rr = make(clock, feed, broker, hold_to_expiry=True)
        runners.append(rr)
        return rr
    strat = QqqCreditSpreadStrategy(params=QqqSpreadParams(hold_to_expiry=hold))
    strat.key = KEY
    monkeypatch.setattr(strat, "build_runner", build)
    monkeypatch.setitem(registry._STRATEGIES, "qqq_credit_spread", strat)

    async def fake_sleep(seconds):
        clock.t += timedelta(seconds=seconds)
        await asyncio.sleep(0)
    strat._kill_sleep = fake_sleep
    return clock, feed, broker, strat, runners


async def _drain(strat):
    t = strat._kill_classify_task
    if t is not None:
        await asyncio.wait_for(t, 10)


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
@pytest.mark.parametrize("pressed,kill_s,runs", [
    (PLAN.close, 0, True),                                  # 16:00:00
    (PLAN.close + timedelta(minutes=2), 0, True),           # 16:02
    (PLAN.close + timedelta(minutes=3, seconds=55), 8, True),   # a slow kill_all past 16:04
    (PLAN.close + timedelta(minutes=5), 0, True),           # worker still retrying the bar
    (PLAN.close - timedelta(minutes=1), 0, False),          # 15:59: the kill flattens (KH1)
])
async def test_kh2_the_kill_endpoint_classifies_a_held_day(monkeypatch, pressed, kill_s, runs):
    clock, feed, broker, strat, runners = await _kill_setup(monkeypatch, BETWEEN, pressed)
    dash = _patch_kill(monkeypatch, kill_seconds=kill_s, clock=clock)
    monkeypatch.setattr(dash, "_now_et", lambda: pressed)
    n = len(broker.submits)
    await dash.kill_switch()
    await _drain(strat)
    sess = await store.get_session(KEY, DAY)
    assert len(broker.submits) == n                                 # no orders
    if runs:
        assert sess["status"] == "expiry_pending" and sess["data"]["held_to_expiry"]["kind"] == "pin"
        assert sum("PIN at the close" in m for rr in runners for m in rr.alerts) == 1
        assert [x["session_date"] for x in await store.held_pin_sessions(KEY)] == [DAY]
    else:
        assert runners == [] and sess["status"] == "open"


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_kh2_nothing_runs_for_a_day_already_classified_or_with_hold_off(monkeypatch):
    clock, feed, broker, strat, runners = await _kill_setup(
        monkeypatch, OTM, PLAN.close + timedelta(minutes=2), hold=False)
    dash = _patch_kill(monkeypatch)
    monkeypatch.setattr(dash, "_now_et", lambda: PLAN.close + timedelta(minutes=2))
    await dash.kill_switch()
    assert strat._kill_classify_task is None
    strat._params = type(strat.params)(hold_to_expiry=True)
    sess = await store.get_session(KEY, DAY)
    sess["data"]["after_close_alerted"] = True
    await store.save(sess)
    await dash.kill_switch()
    assert strat._kill_classify_task is None and runners == []


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_kh2_a_second_kill_reuses_the_one_in_flight(monkeypatch):
    pressed = PLAN.close + timedelta(minutes=2)
    clock, feed, broker, strat, runners = await _kill_setup(monkeypatch, OTM, pressed)
    dash = _patch_kill(monkeypatch)
    monkeypatch.setattr(dash, "_now_et", lambda: pressed)
    await dash.kill_switch()
    first = strat._kill_classify_task
    await dash.kill_switch()
    assert strat._kill_classify_task is first
    await _drain(strat)
    sess = await store.get_session(KEY, DAY)
    assert len(runners) == 1 and sess["realized_pnl"] == pytest.approx(25.0)
    assert sum("held to expiry" in m for rr in runners for m in rr.alerts) == 1


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_kh2_a_failure_inside_the_one_shot_is_alerted(monkeypatch):
    sent = []

    async def capture(kind, msg, data=None):
        sent.append(msg)
    monkeypatch.setattr("app.services.alerts.send_alert", capture)
    pressed = PLAN.close + timedelta(minutes=2)
    clock, feed, broker, strat, runners = await _kill_setup(monkeypatch, OTM, pressed)

    async def boom(day=None):
        raise RuntimeError("db down")
    monkeypatch.setattr(strat, "classify_held_day", boom)
    dash = _patch_kill(monkeypatch)
    monkeypatch.setattr(dash, "_now_et", lambda: pressed)
    await dash.kill_switch()
    await _drain(strat)
    assert any("classification after the kill switch failed" in m for m in sent)


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_kh2_giving_up_after_the_retries_alerts(monkeypatch):
    sent = []

    async def capture(kind, msg, data=None):
        sent.append(msg)
    monkeypatch.setattr("app.services.alerts.send_alert", capture)
    pressed = PLAN.close + timedelta(minutes=2)
    clock, feed, broker, strat, runners = await _kill_setup(monkeypatch, OTM, pressed)
    broker.transient_fails = 10**6                                 # Alpaca down
    dash = _patch_kill(monkeypatch)
    monkeypatch.setattr(dash, "_now_et", lambda: pressed)
    await dash.kill_switch()
    await _drain(strat)
    assert (await store.get_session(KEY, DAY))["status"] == "open"
    assert any("could not finish" in m for m in sent)


# --- the rest of CODE REVIEWER's list on b8aa497 -------------------------------------------
@pytest.mark.asyncio
async def test_rev_c6_the_two_hour_cap_runs_from_the_first_failure_per_day():
    clock, feed, broker, r = await _held()
    await run_until(r, clock, PLAN.close + timedelta(minutes=4), max_steps=4000)
    broker.transient_fails = 10**6
    await run_until(r, clock, PLAN.close + timedelta(hours=1), max_steps=8000)
    assert (await store.get_session(KEY, DAY))["status"] == "open"       # still retrying
    await run_until(r, clock, PLAN.close + timedelta(hours=2, minutes=10), max_steps=20000)
    assert (await store.get_session(KEY, DAY))["status"] == "error"      # 2 h of failures


@pytest.mark.asyncio
async def test_rev_c6_a_late_restart_gets_its_own_two_hours():
    clock, feed, broker, r = await _held()
    clock.t = PLAN.close + timedelta(hours=3)                    # restart at 19:00
    broker.transient_fails = 3
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    for _ in range(10):
        await r2.step()
    assert (await store.get_session(KEY, DAY))["status"] == "expiry_pending"


@pytest.mark.asyncio
async def test_rev_c7_held_pin_sessions_filters():
    for d, status, shares, key in [(date(2026, 11, 16), "expiry_pending", 100, KEY),
                                   (date(2026, 11, 17), "expiry_pending", 0, KEY),
                                   (date(2026, 11, 18), "settled", 100, KEY),
                                   (date(2026, 11, 19), "expiry_pending", 100, "other_key")]:
        sess = await store.create_session(key, d, status=status)
        sess["data"]["held_to_expiry"] = {"kind": "pin", "expected_shares": shares}
        await store.save(sess)
    try:
        assert [x["session_date"] for x in await store.held_pin_sessions(KEY)] == [date(2026, 11, 16)]
    finally:
        from sqlalchemy import delete
        from app.db.base import session_scope
        from app.db.models import QqqSpreadSession
        async with session_scope() as s:
            await s.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == "other_key"))


@pytest.mark.asyncio
async def test_rev_c7_a_one_leg_itm_long_expects_short_shares_on_a_put():
    clock, feed, broker, r = await _held(px=ITM, qty=2)
    await run_until(r, clock, at(15, 46), max_steps=4000)
    broker.net = {SHORT: 0, LONG: 2}
    sess = await _to_close(r, clock)
    assert sess["data"]["held_to_expiry"]["expected_shares"] == -200


@pytest.mark.asyncio
async def test_rev_c_the_bar_retry_is_quiet():
    clock, feed, broker, r = await _held()
    cut = int((PLAN.close - timedelta(minutes=1)).timestamp() * 1000)
    feed.bars = [b for b in feed.bars if b["time"] != cut]
    await run_until(r, clock, PLAN.close + timedelta(minutes=9), max_steps=8000)
    assert not [j for j in r.journal if "no 15:59 bar" in j]               # spot not used yet
    assert not [m for m in r.alerts if "cannot reach" in m]
    await run_until(r, clock, PLAN.close + timedelta(minutes=12), max_steps=8000)
    assert len([j for j in r.journal if "no 15:59 bar" in j]) == 1


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [
    (PLAN.close - timedelta(minutes=1), PLAN.close + timedelta(minutes=2)),    # 15:59 -> 16:02
    (datetime.combine(DAY, time(11, 0), ET), datetime.combine(DAY, time(17, 0), ET))])
async def test_kh2_a_day_the_kill_already_flattened_is_closed_not_an_error(
        monkeypatch, first, second):
    """CODE REVIEWER on cd302d0: the first kill (before the bell) flattened the spread
    but the row stays 'open'; a second kill after the bell runs the one-shot, which sees
    the ledger and the account flat with no Alpaca fill: closed (flat), never a false
    'still open after the close'."""
    clock, feed, broker, strat, runners = await _kill_setup(monkeypatch, OTM, first)
    dash = _patch_kill(monkeypatch)
    inner = dash.engine_manager.kill_all
    calls = {"n": 0}

    async def kill_all(flatten=None):
        calls["n"] += 1
        if calls["n"] == 1:
            broker.net = {SHORT: 0, LONG: 0}            # flatten_all's tagged closes filled
        return await inner(flatten=flatten)
    monkeypatch.setattr(dash.engine_manager, "kill_all", kill_all)
    monkeypatch.setattr(dash, "_now_et", lambda: first)
    await dash.kill_switch()
    assert strat._kill_classify_task is None
    clock.t = second
    monkeypatch.setattr(dash, "_now_et", lambda: second)
    await dash.kill_switch()
    await _drain(strat)
    sess = await store.get_session(KEY, DAY)
    alerts = [m for rr in runners for m in rr.alerts]
    assert not any("still open after the close" in m for m in alerts)
    assert sess["status"] == "closed" and "flat at Alpaca" in sess["reason"]


@pytest.mark.asyncio
async def test_kh2_a_kill_at_20_00_with_both_sides_flat_and_no_broker_fill():
    clock, feed, broker, r = await _held()
    broker.net = {SHORT: 0, LONG: 0}
    clock.t = datetime.combine(DAY, time(20, 0), ET)
    r2 = make(clock, feed, broker, hold_to_expiry=True)
    assert await r2.classify_once(DAY) == "closed"
    assert not any("still open after the close" in m for m in r2.alerts)


@pytest.mark.asyncio
async def test_kh2_the_one_shot_and_a_restarted_worker_classify_once():
    """Both reach 16:04 together (both waiting on a late 15:59 bar): one classification,
    one alert - the second sees the first's result."""
    clock, feed, broker, r = await _held(px=BETWEEN)
    clock.t = PLAN.close + timedelta(minutes=11)
    a = make(clock, feed, broker, hold_to_expiry=True)
    b = make(clock, feed, broker, hold_to_expiry=True)
    await asyncio.gather(a.classify_once(DAY), b.classify_once(DAY))
    assert sum("PIN at the close" in m for m in a.alerts + b.alerts) == 1
    assert (await store.get_session(KEY, DAY))["status"] == "expiry_pending"


@pytest.mark.asyncio
async def test_a_leg_record_left_open_by_an_earlier_kill_never_blocks_the_next_entry():
    """Every trading day trades: an earlier day whose kill closed one leg (unknown price)
    and left the other's record open, unbooked, doesn't stop or shrink today's entry."""
    from app.db.base import session_scope
    from app.db.models import TradeRecord
    old = await store.create_session(KEY, DAY - timedelta(days=1), status="open")
    ids = await store.open_leg_trades(KEY, "QQQ261115P00650000", "QQQ261115P00649000", 1,
                                      0.5, 0.2, PLAN.entry - timedelta(days=1))
    async with session_scope() as s:
        (await s.get(TradeRecord, ids["sell"])).status = "closed"
    old["data"].update(trade_ids=ids, open_qty=1, signal={
        "right": "P", "short_strike": 650.0, "long_strike": 649.0,
        "short_symbol": "QQQ261115P00650000", "long_symbol": "QQQ261115P00649000"})
    await store.save(old)
    await _held(qty=2)                                   # asserts today's 2 spreads are open
