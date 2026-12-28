"""After a Kill: the real prices come from Alpaca's fills, and until they do every figure
says "price unknown" - never $0, never half a spread. Made-up prices: the 663/664 call
spread sold at 0.80 / 0.40; the kill's market orders fill at 0.50 unless said otherwise."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.db import base
from app.db.models import QqqSpreadSession, StrategyFeeActual, StrategyState, TradeRecord
from app.engine import kill_followup as kf
from app.engine import kill_prices, kill_records
from app.services import journal, strategy_positions
from app.strategies.qqq_credit_spread import expiry, store
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.test_kill_keeps_held_records import (AT_1400, AT_1550, _booked_sweep, _clock, _kill,
                                                _liquidate, _positions, _spread, x)  # noqa: F401
from tests.test_qqq_expiry import AFTER_DEC2, C663, C664, DEC2, KEY, _fill, _nta, _stock, _trades
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("armed")        # these press Kill (ADR-0029)

REAL = kill_prices.book_kill_prices


@pytest_asyncio.fixture
async def p(x, monkeypatch):  # noqa: F811
    """The kill double with the real price booking and ADR-0012's $0.04 fee estimate."""
    monkeypatch.setattr(kill_prices, "book_kill_prices", REAL)
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", 0.04)
    yield x


async def _day_spread(p, qty=1):
    sess = await _spread(p, qty=qty)
    sess["data"]["fees"] = round(0.08 * qty, 2)              # the entry's, as the runner books
    await store.save(sess)


async def _hide_prices(monkeypatch):
    async def not_yet():
        return 0
    monkeypatch.setattr(kill_prices, "book_kill_prices", not_yet)


async def _legs():
    return {t.symbol: (t.status, t.exit_price, t.pnl) for t in await _trades()}


async def _on_the_day():
    """The double closes records at the wall clock; put those exits on the test's day."""
    async with base.session_scope() as db:
        from sqlalchemy import select
        for t in (await db.execute(select(TradeRecord).where(
                TradeRecord.status == "closed"))).scalars():
            if t.exit_price is None:
                t.exit_time = AT_1400


async def _left(p, monkeypatch, leg):
    """The kill fills one leg only; ``leg`` stays and expires worthless. Prices not read."""
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    p.fill = {leg: 0}
    await _kill()
    oid = next(k for k, o in p.state["orders"].items() if o["symbol"] == leg)
    p.state["orders"][oid]["status"] = "canceled"
    gone, side = (C663, "buy") if leg == C664 else (C664, "sell")
    kid = next(k for k, o in p.state["orders"].items() if o["symbol"] == gone)
    _clock(monkeypatch, AFTER_DEC2)
    p.state["positions"] = []
    p.state["activities"] += [_fill("f1", gone, kid, side, DEC2),
                              _nta("OPEXP", leg, 1 if leg == C663 else -1, "e", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    await _on_the_day()
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] is None


# --- the real prices ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_full_kill_is_booked_at_its_real_prices_at_once(p):
    await _day_spread(p)
    out = await _kill()
    assert out["fully_flat"] is True and out["trades_closed"] == 2
    # Short (0.80 - 0.50) x 100 - 0.08 fees; long (0.50 - 0.40) x 100 - 0.08 fees.
    assert await _legs() == {C663: ("closed", 0.5, 29.92), C664: ("closed", 0.5, 9.92)}
    row = await store.get_session(KEY, DEC2)
    assert (row["status"], row["realized_pnl"], row["data"]["fees"]) == ("closed", 39.84, 0.16)
    assert "closed by the kill switch: short bought back at 0.50 and long sold at 0.50" in row["reason"]
    assert row["data"]["kill_close"]["short"]["order_ids"] == ["k1"]
    day, = await journal.get_calendar(DEC2, DEC2)
    assert (day["realized_pnl"], day["unpriced_count"], day["win_rate"]) == (39.84, 0, 1.0)
    assert (day["fees"], day["gross"]) == (0.16, 40.0)


@pytest.mark.asyncio
async def test_booking_twice_changes_nothing(p):
    await _day_spread(p)
    await _kill()
    before = await _legs(), await store.get_session(KEY, DEC2)
    assert await REAL() == 0
    await _kill()
    after = await _legs(), await store.get_session(KEY, DEC2)
    assert before == after


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [{C663}, {C663, C664}], ids=["one reply", "both replies"])
async def test_an_order_whose_reply_was_lost_is_still_found(p, monkeypatch, lost):
    """The request timed out but the order landed and filled: the app never got its order
    id, only the client id it had chosen."""
    import httpx

    from app.broker import alpaca_client as ac
    await _day_spread(p)
    real = ac.request

    async def request(method, path, *, json=None, **kw):
        out = await real(method, path, json=json, **kw)
        if method == "POST" and json["symbol"] in lost:
            raise httpx.ReadTimeout("made-up")
        return out
    monkeypatch.setattr(ac, "request", request)
    await _kill()
    await kf.second_pass(0)
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] == 39.84


@pytest.mark.asyncio
async def test_no_alert_when_the_price_is_booked_in_the_same_pass(p):
    await _day_spread(p)
    p.fill = {C663: 0, C664: 0}
    await _kill()
    p.land("k1", 1)
    p.land("k2", 1)
    await asyncio.gather(*list(kf._bg))
    p.state["alerts"].clear()
    await kf.second_pass(0)
    await asyncio.gather(*list(kf._bg))
    assert not any("price unknown" in m for _, m in p.state["alerts"])


@pytest.mark.asyncio
@pytest.mark.parametrize("priced", [True, False])
async def test_a_slow_recheck_still_finishes_after_the_kills_reply(p, monkeypatch, priced):
    """The reply stops waiting, the re-check goes on: what it closes is priced or alerted."""
    from app.routers import dashboard
    monkeypatch.setattr(dashboard, "RECHECK_WAIT", 0.0)
    if not priced:
        await _hide_prices(monkeypatch)
    _clock(monkeypatch, AT_1550)
    await _day_spread(p)
    _liquidate(p, (C663, "buy", 0.30))                  # the re-check closes this one's record
    out = await _kill()
    assert out["fully_flat"] is True and kill_records._running
    await asyncio.gather(*list(kill_records._running))
    await asyncio.gather(*list(kf._bg))
    assert {s for s, _, _ in (await _legs()).values()} == {"closed"}
    alerted = any("price unknown" in m for _, m in p.state["alerts"])
    assert alerted is not priced
    assert ((await store.get_session(KEY, DEC2))["realized_pnl"] is not None) is priced


@pytest.mark.asyncio
async def test_rechecks_never_overlap(p, monkeypatch):
    active, most = [], []

    async def slow():
        active.append(1)
        most.append(len(active))
        await asyncio.sleep(0.01)
        active.pop()
        return []
    monkeypatch.setattr(kill_records, "close_flat_records", slow)
    await asyncio.gather(*(kill_records.recheck() for _ in range(3)))
    assert most == [1, 1, 1]


@pytest.mark.asyncio
async def test_the_no_price_alert_is_once_per_day_whatever_its_words(p, monkeypatch):
    await _left(p, monkeypatch, C664)
    sess = await store.get_session(KEY, DEC2)
    assert "kill-no-price" in sess["data"]["expiry_alerts"]


@pytest.mark.asyncio
async def test_an_unreadable_liquidation_holds_back_only_its_own_day(p, monkeypatch):
    from app.broker import ledger
    await _day_spread(p)

    async def bad(symbols):
        raise ValueError("no fill price")
    monkeypatch.setattr(ledger, "broker_expiration_fills", bad)
    await _kill()                                             # nothing raised, nothing booked
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] is None


@pytest.mark.asyncio
async def test_a_price_that_cant_be_read_yet_is_retried(p):
    await _day_spread(p)
    real, p.land = p.land, None

    def no_price(oid, filled):
        real(oid, filled)
        p.state["orders"][oid]["filled_avg_price"] = None
    p.land = no_price
    await _kill()
    assert await _legs() == {C663: ("closed", None, None), C664: ("closed", None, None)}
    for oid in ("k1", "k2"):
        real(oid, 1)
    p.mode = "down"
    await kf.second_pass(0)                                   # Alpaca unreadable: still unknown
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] is None
    p.mode = "ok"
    await expiry.reconcile_pending_qqq_expiries(now=AT_1400 + timedelta(minutes=5))
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] == 39.84


@pytest.mark.asyncio
@pytest.mark.parametrize("leg, price, pnl", [
    (C664, 0.0, 29.92 - 40.04), (C663, 0.0, 9.92 + 79.96)], ids=["long left", "short left"])
async def test_a_half_closed_day_gets_its_real_result(p, monkeypatch, leg, price, pnl):
    await _left(p, monkeypatch, leg)
    assert await REAL() == 1
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] == pytest.approx(pnl)
    assert "pnl_unknown" not in row["data"] and row["data"]["fees"] == 0.12
    assert (await _legs())[leg][1] == price
    assert await REAL() == 0


@pytest.mark.asyncio
async def test_a_pin_day_is_priced_once_its_shares_are_sold(p, monkeypatch):
    """The kill sold the long only, the short was assigned, a later kill covered the shares:
    settled with no P&L and no ``pnl_unknown`` marker - still "price unknown" on every
    screen, then booked: legs plus shares."""
    from app.engine import kill_share_close
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    p.fill = {C663: 0}
    await _kill()
    p.state["orders"]["k1"]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    p.state["positions"] = [{"symbol": "QQQ", "qty": "-100", "side": "short",
                             "avg_entry_price": "663", "asset_class": "us_equity"}]
    p.state["activities"] += [_fill("f", C664, "k2", "sell", DEC2),
                              _nta("OPASN", C663, 1, "a", DEC2), _stock(-100, 663, "a", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    await _on_the_day()
    assert (await store.get_session(KEY, DEC2))["status"] == "shares_open"
    day, = await journal.get_calendar(DEC2, DEC2)
    assert day["realized_pnl"] is None and day["unpriced_count"] == 1

    later = AFTER_DEC2 + timedelta(minutes=10)
    _clock(monkeypatch, later)
    monkeypatch.setattr(kill_share_close, "_now", lambda: later)
    real = p.land

    def land(oid, filled):
        real(oid, filled)
        if p.state["orders"][oid]["symbol"] == "QQQ":
            p.state["orders"][oid]["filled_avg_price"] = "664"
    p.land = land
    await _kill()
    await expiry.reconcile_pending_qqq_expiries(now=later)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] is None
    assert "pnl_unknown" not in row["data"]
    days = await journal.get_calendar(DEC2, later.date())
    assert [(d["realized_pnl"], d["unpriced_count"]) for d in days] == [(None, 1), (None, 1)]

    assert await REAL() == 1
    # Short assigned: +80 - 0.04. Long: +10 - 0.08. 100 shares short at 663, covered at 664.
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] == pytest.approx(89.88 - 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [True, False], ids=["sweep booked", "sweep unbooked"])
async def test_alpaca_took_one_spread_and_the_kill_two(p, monkeypatch, booked):
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", 0.0)
    _clock(monkeypatch, AT_1550)
    if booked:
        await _booked_sweep(p)
    else:
        await _spread(p, qty=3)
        _liquidate(p, (C663, "buy", 0.30), (C664, "sell", 0.10))
        _positions(p, 2, 2)
    await _kill()
    row = await store.get_session(KEY, DEC2)
    # Alpaca: (0.80-0.30) - (0.40-0.10) = 0.20; the kill: 0.30 + 0.10 = 0.40 on each of 2.
    fees = 0.0 if not booked else round(sum(t.quantity for t in await _trades()) * 0, 2)
    assert row["realized_pnl"] == pytest.approx(20 + 80 - fees)
    assert {t.quantity for t in await _trades()} == {3.0}


@pytest.mark.asyncio
async def test_fees_add_up_across_alpacas_part_and_the_kills(p, monkeypatch):
    """3 spreads, one liquidated by Alpaca and booked, two closed by the kill: the day, its
    legs and its fee figure agree to the cent."""
    _clock(monkeypatch, AT_1550)
    await _booked_sweep(p)
    sess = await store.get_session(KEY, DEC2)
    sess["data"]["fees"] = round(float(sess["data"].get("fees") or 0.0) + 0.24, 2)   # the entry
    await store.save(sess)
    await _kill()
    row = await store.get_session(KEY, DEC2)
    assert row["realized_pnl"] == pytest.approx(sum(t.pnl for t in await _trades()))
    assert row["realized_pnl"] + row["data"]["fees"] == pytest.approx(100.0)
    assert row["data"]["fees"] == pytest.approx(3 * 2 * 2 * 0.04)      # 3 x 2 legs x in, out


@pytest.mark.asyncio
async def test_a_start_reading_the_day_meanwhile_never_wipes_the_booked_price(p, monkeypatch):
    """QQQ LIVE: the next day's Start reads the old day and waits for Alpaca; the price is
    booked during that wait; the Start then writes its older copy back."""
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    await _kill()
    _clock(monkeypatch, AFTER_DEC2)
    r = QqqCreditSpreadStrategy().build_runner()
    real = r.broker.broker_expiration_fills

    async def slow(symbols):
        assert await REAL() == 1
        return await real(symbols)
    monkeypatch.setattr(r.broker, "broker_expiration_fills", slow)
    old, = await store.unresolved_before(KEY, AFTER_DEC2.date())
    await r._resolve_stale(old)
    row = await store.get_session(KEY, DEC2)
    assert (row["status"], row["realized_pnl"], row["data"]["fees"]) == ("closed", 39.84, 0.16)
    row["reason"] = "a later save of a fresh copy still works"
    await store.save(row)
    assert (await store.get_session(KEY, DEC2))["reason"] == row["reason"]


@pytest.mark.asyncio
async def test_a_stale_copy_never_books_a_close_over_the_kills_prices(p, monkeypatch):
    """The same race through the runner's other writer, close_legs_and_save."""
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    await _kill()
    stale = await store.get_session(KEY, DEC2)
    _clock(monkeypatch, AFTER_DEC2)
    assert await REAL() == 1
    before = await _legs(), await store.get_session(KEY, DEC2)
    booked = await store.close_legs_and_save(
        stale, stale["data"]["trade_ids"], {"sell": 0.1, "buy": 0.1}, AFTER_DEC2,
        lambda amount: stale.update(status="closed", realized_pnl=amount))
    assert booked is None
    assert (await _legs(), await store.get_session(KEY, DEC2)) == before


@pytest.mark.asyncio
async def test_fills_that_dont_add_up_stay_unknown_and_alert_once(p, monkeypatch):
    """The kill closed 2 of 3, the last one expired: no exact price for the record."""
    await _day_spread(p, qty=3)
    p.fill = {C663: 2, C664: 2}
    await _kill()
    for oid in ("k1", "k2"):
        p.state["orders"][oid]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    p.state["positions"] = []
    p.state["activities"] += [{**_fill("f1", C663, "k1", "buy", DEC2), "qty": "2"},
                              {**_fill("f2", C664, "k2", "sell", DEC2), "qty": "2"}]
    for _ in range(3):
        await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    assert {s for s, _, _ in (await _legs()).values()} == {"closed"}
    assert (await store.get_session(KEY, DEC2))["realized_pnl"] is None
    alerts = [m for _, m in p.state["alerts"] if "don't add up" in m]
    assert len(alerts) == 1 and alerts[0].startswith(f"QQQ spread {DEC2} ")


@pytest.mark.asyncio
async def test_a_day_that_was_never_killed_is_never_touched(p):
    """Closed with no price outside the strategy (by hand at Alpaca): another order on the
    same contracts, the app's own included, is no kill order."""
    sess = await _spread(p, status="stopped")
    await store.close_leg_trades_unpriced(sess["data"]["trade_ids"], AT_1400)
    from app.broker import alpaca_client as ac
    for i, (sym, side, coid) in enumerate([(C663, "buy", "by-hand"), (C664, "sell", ac.tag("other"))]):
        p.state["orders"][f"h{i}"] = {
            "id": f"h{i}", "client_order_id": coid, "symbol": sym, "side": side, "qty": "1",
            "order_class": "simple", "filled_qty": "1", "filled_avg_price": "0.2",
            "status": "filled", "submitted_at": "2026-12-02T19:30:00Z",
            "filled_at": "2026-12-02T19:30:01Z", "asset_class": "us_option"}
    before = await _legs(), await store.get_session(KEY, DEC2)
    assert await REAL() == 0
    assert (await _legs(), await store.get_session(KEY, DEC2)) == before


@pytest.mark.asyncio
async def test_todays_day_of_a_restarted_strategy_is_left_to_its_worker(p, monkeypatch):
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    await _kill()
    async with base.session_scope() as db:
        (await db.get(StrategyState, KEY)).status = "scanning"
    assert await REAL() == 0
    _clock(monkeypatch, AFTER_DEC2)
    assert await REAL() == 1


@pytest.mark.asyncio
async def test_a_late_booking_moves_the_fee_estimate_with_it(p, monkeypatch):
    """Alpaca's real fees replace the estimate inside the P&L: both must change together."""
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    await _kill()
    async with base.session_scope() as db:
        db.add(StrategyFeeActual(strategy_key=KEY, day=DEC2, fee_ids={}, estimated=0.08,
                                 actual=0.14, status="complete"))
    assert await REAL() == 1
    day, = await journal.get_calendar(DEC2, DEC2)
    assert (day["realized_pnl"], day["fees"], day["gross"]) == (39.86, 0.14, 40.0)


# --- "price unknown" until then ---------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("leg", [C664, C663], ids=["long left", "short left"])
async def test_no_screen_shows_half_a_spread_or_zero(p, monkeypatch, leg):
    """QQQ LIVE's repro: the Journal showed the surviving leg alone (-40 or +80)."""
    from app.routers import strategies as r
    await _left(p, monkeypatch, leg)
    day, = await journal.get_calendar(DEC2, DEC2)
    detail = await journal.get_day_detail(DEC2)
    for d in (day, detail):
        assert d["realized_pnl"] is None and d["gross"] is None and d["fees"] is None
        assert d["unpriced_count"] == 1                      # one spread, not two legs
        assert [(b["key"], b["pnl"], b["gross"], b["unpriced_count"]) for b in d["by_strategy"]] \
            == [(KEY, None, None, 1)]
    assert day["win_count"] == 0 and day["win_rate"] is None and day["closed_count"] == 2
    flagged = {t["symbol"]: t.get("price_unknown") for t in detail["trades"]}
    assert flagged == {leg: None, (C663 if leg == C664 else C664): True}
    lost = next(t for t in detail["trades"] if t.get("price_unknown"))
    assert (lost["exit_price"], lost["pnl"], lost["return_pct"]) == (None, None, None)

    strat = QqqCreditSpreadStrategy()
    view = await strategy_positions.holdings(strat, DEC2)
    assert view["realized_pnl"] is None and view["unpriced_count"] == 1
    assert sum(bool(c.get("price_unknown")) for c in view["closed_positions"]) == 1
    rows, _ = await r._daily_rows(strat)
    assert rows["2026-12-02"]["pnl"] is None and rows["2026-12-02"]["unpriced_count"] == 1
    record = await strat.research_record()
    assert (record["sessions"], record["wins"], record["unpriced_count"]) == (0, 0, 1)


async def _another_day(day, pnl):
    """A normal, fully priced earlier day of the same strategy."""
    async with base.session_scope() as db:
        at = datetime(day.year, day.month, day.day, 20, tzinfo=timezone.utc)
        db.add(QqqSpreadSession(strategy_key=KEY, session_date=day, status="closed",
                                realized_pnl=pnl, data={}))
        db.add(TradeRecord(strategy_key=KEY, symbol="QQQ261201C00660000", side="sell",
                           quantity=1.0, entry_price=1.0, exit_price=0.5, entry_time=at,
                           exit_time=at, status="closed", transmitted=True, pnl=pnl))


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [False, True], ids=["nothing known", "one known day"])
async def test_month_and_year_figures(p, monkeypatch, known):
    from app.routers import strategies as r
    await _left(p, monkeypatch, C664)
    if known:
        await _another_day(DEC2 - timedelta(days=1), 25.0)
    strat = QqqCreditSpreadStrategy()
    today = AFTER_DEC2.date()
    cal = await r._calendar(strat, 2026, today, [])
    december = cal["months"][11]
    assert (december["sessions"], december["unpriced_count"]) == (int(known), 1)
    assert cal["total_unpriced_count"] == cal["month_to_date_unpriced_count"] == 1
    assert cal["today_unpriced_count"] == 0 and cal["wins"] == int(known)
    assert cal["months"][10]["unpriced_count"] == 0
    # Every period figure: the known day's, or null when nothing in it is known - never 0.
    periods = [(december["pnl"], december["fees"], december["gross"]),
               *((cal[n], cal[f"{n}_fees"], cal[f"{n}_gross"])
                 for n in ("total", "month_to_date", "year_to_date"))]
    assert periods == [(25.0, 0.0, 25.0) if known else (None, None, None)] * 4
    # A period with no trade at all keeps its plain 0.
    november = cal["months"][10]
    assert (november["pnl"], november["fees"], november["gross"]) == (0, 0, 0)
    past = await r._calendar(strat, 2025, today, [])
    assert (past["total"], past["total_fees"], past["total_unpriced_count"]) == (0, 0, 0)
    monkeypatch.setattr(r, "list_strategies", lambda: [strat])
    monkeypatch.setattr("app.services.strategy_summary.today_et", lambda *a: today)
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: AFTER_DEC2)
    (row,), _ = await r._summaries()
    assert (row["month_unpriced_count"], row["year_unpriced_count"]) == (1, 1)
    assert (row["month_pnl"], row["year_pnl"]) == ((25.0, 25.0) if known else (None, None))


@pytest.mark.asyncio
async def test_live_positions_today_says_unknown_not_zero(p, monkeypatch):
    from app.routers import strategies as r
    await _hide_prices(monkeypatch)
    await _day_spread(p)
    await _kill()
    await _on_the_day()
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: AT_1400)
    snap = (await r.live_positions(strategy=KEY))["strategies"][KEY]
    assert snap["realized_pnl"] is None and snap["gross_realized"] is None
    assert snap["unpriced_count"] == 1
    assert [c["price_unknown"] for c in snap["closed_positions"]] == [True, True]


@pytest.mark.asyncio
async def test_a_known_strategy_beside_an_unknown_one(p, monkeypatch):
    """The day keeps what is known, with its own fees, and says what it leaves out."""
    await _left(p, monkeypatch, C664)
    async with base.session_scope() as db:
        at = datetime(2026, 12, 2, 18, tzinfo=timezone.utc)
        db.add(TradeRecord(strategy_key="someone_else", symbol="AAPL", side="buy", quantity=1.0,
                           entry_price=10.0, exit_price=40.0, entry_time=at, exit_time=at,
                           status="closed", pnl=30.0))
    day, = await journal.get_calendar(DEC2, DEC2)
    assert (day["realized_pnl"], day["unpriced_count"]) == (30.0, 1)
    assert (day["win_count"], day["win_rate"]) == (1, 1.0)
    assert {b["key"]: b["pnl"] for b in day["by_strategy"]} == {KEY: None, "unattributed": 30.0}
