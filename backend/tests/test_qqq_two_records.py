"""ADR-0032, phase 2b: the saved days of two QQQ spreads are counted, booked and recovered
apart, each under its own strategy, also in a version that doesn't have range-edge."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import qqq_keys
from app.broker import ledger
from app.db import base
from app.db.models import LogEntry, QqqSpreadSession, TradeRecord
from app.engine import recovery
from app.engine.reconciliation import fetch_snapshot, reconcile
from app.strategies import registry
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_expiry import _nta, _stock, broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("armed")
MAIN, EDGE = "qqq_credit_spread", "qqq_range_edge"
DAY = date(2026, 12, 2)
AFTER = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
MORNING = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
MS, ML = "QQQ261202C00663000", "QQQ261202C00664000"          # main: calls 663/664
ES, EL = "QQQ261202C00666000", "QQQ261202C00667000"          # range-edge: calls 666/667


async def held(state, key, short, long, day=DAY, tag=None):
    """A day held to expiry, as the runner leaves it at 16:04."""
    oid, strike = f"{key}-{day:%m%d}", int(short[-8:]) / 1000
    legs = [{"id": f"{oid}-{r}", "symbol": sym, "side": side, "filled_qty": "1", "filled_avg_price": px,
             "status": "filled"} for r, sym, side, px in (("s", short, "sell", "0.30"), ("l", long, "buy", "0.10"))]
    state["orders"][oid] = {"id": oid, "client_order_id": f"tsys-{tag or key}-QQQ-{oid}"[:128],
                            "order_class": "mleg", "status": "filled", "filled_qty": "1", "symbol": "",
                            "legs": legs}
    state["activities"] += [{"id": f"{oid}-f{r}", "activity_type": "FILL", "type": "fill", "symbol": sym,
                             "order_id": f"{oid}-{r}", "side": side, "qty": "1", "date": day.isoformat()}
                            for r, sym, side in (("s", short, "sell_short"), ("l", long, "buy"))]
    sess = await store.create_session(key, day, status="open")
    ids = await store.open_leg_trades(key, short, long, 1, 0.30, 0.10,
                                      datetime.combine(day, datetime.min.time(), timezone.utc))
    sess["data"].update(
        signal={"ticker": "QQQ", "session_date": day.isoformat(), "right": "C", "short_strike": strike,
                "long_strike": strike + 1, "short_symbol": short, "long_symbol": long},
        quantity=1, trade_ids=ids, entry_quantity=1, open_qty=1, filled_credit=0.20,
        entry_order={"status": "filled", "order_ids": [oid]}, final_close={"done": True}, after_close_alerted=True)
    sess["status"], sess["reason"] = "error", "position still open after the close"
    await store.save(sess)
    return await store.get_session(key, day)


def worthless(state, short, long, day=DAY):
    state["activities"] += [_nta("OPEXP", short, 1, f"exp-{short}", day), _nta("OPEXP", long, -1, f"exp-{long}", day)]


def assigned(state, short, long, day=DAY):
    """Only the short leg ends in the money: 100 shares short are delivered."""
    strike = int(short[-8:]) / 1000
    state["activities"] += [_nta("OPASN", short, 1, f"asn-{short}", day), _stock(-100, strike, f"asn-{short}", day),
                            _nta("OPEXP", long, -1, f"exp-{long}", day)]


def alpaca_buys_back(state, *orders):
    for i, qty in enumerate(orders):
        state["orders"][f"liq{i}"] = {
            "id": f"liq{i}", "client_order_id": f"liq{i}-uuid", "symbol": "QQQ", "side": "buy", "order_class": "simple",
            "asset_class": "us_equity", "qty": str(qty), "filled_qty": str(qty), "filled_avg_price": "665",
            "status": "filled", "submitted_at": "2026-12-03T15:30:00Z", "filled_at": "2026-12-03T15:30:02Z",
            "origin": "broker", "broker_reason": "liquidation"}


def shares(state, qty):
    state["positions"] = [{"symbol": "QQQ", "qty": str(qty), "side": "short" if qty < 0 else "long",
                           "avg_entry_price": "663", "asset_class": "us_equity"}] if qty else []


@pytest.fixture(autouse=True)
def now(monkeypatch):
    def at(t):
        monkeypatch.setattr(ledger, "_now", lambda: t.astimezone(ledger._ET))
    at(AFTER)
    return at


async def rows():
    return {k: await store.get_session(k, DAY) for k in (MAIN, EDGE)}


async def clean():
    """What startup recovery compares, without its own booking pass."""
    snap = await fetch_snapshot()
    return snap["issues"] + reconcile(snap["positions"], await recovery.local_open_positions()).discrepancies


# --- the next morning ------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_each_days_expiry_is_booked_to_its_own_strategy(broker):          # noqa: F811
    await held(broker, MAIN, MS, ML)
    await held(broker, EDGE, ES, EL)
    assert await ledger.app_net_positions() == {MS: -1, ML: 1, ES: -1, EL: 1}
    # main at its full loss, range-edge worthless
    broker["activities"] += [_nta("OPASN", MS, 1, "a", DAY), _stock(-100, 663, "a", DAY),
                             _nta("OPEXC", ML, -1, "e", DAY), _stock(100, 664, "e", DAY)]
    worthless(broker, ES, EL)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER)
    r = await rows()
    assert {k: (x["status"], x["realized_pnl"]) for k, x in r.items()} == {
        MAIN: ("settled", -80.0), EDGE: ("settled", 20.0)}
    async with base.session_scope() as db:
        legs = (await db.execute(select(TradeRecord.strategy_key, TradeRecord.symbol, TradeRecord.status))).all()
        said = (await db.execute(select(LogEntry.strategy_key, LogEntry.message).where(
            LogEntry.message.like("%Broker confirmed%")))).all()
    assert sorted(legs) == sorted([(MAIN, MS, "closed"), (MAIN, ML, "closed"), (EDGE, ES, "closed"), (EDGE, EL, "closed")])
    assert {(k, m.split(" 2026")[0]) for k, m in said} == {(MAIN, "QQQ spread"), (EDGE, "QQQ edge spread")}
    assert await ledger.app_net_positions() == {} and await clean() == [] and broker["alerts"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_old_days_of_range_edge_count_without_the_strategy(broker, monkeypatch, known):   # noqa: F811
    """After going back to a version without it: one day expired, one with shares delivered."""
    assert ledger.COUNTS_RANGE_EDGE_DAYS is True              # scripts/range_edge_rollback.py reads this line
    if not known:
        monkeypatch.setattr(registry, "_STRATEGIES", {k: s for k, s in registry._STRATEGIES.items() if k != EDGE})
        monkeypatch.setattr(qqq_keys, "QQQ_KEYS", (MAIN,))
    first = DAY - timedelta(days=1)
    a, b = ES.replace("1202", "1201"), EL.replace("1202", "1201")
    await held(broker, EDGE, a, b, day=first)
    worthless(broker, a, b, day=first)
    await held(broker, EDGE, ES, EL)
    assigned(broker, ES, EL)
    shares(broker, -100)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER)
    assert (await store.get_session(EDGE, first))["status"] == "settled"
    assert (await store.get_session(EDGE, DAY))["status"] == "shares_open"
    assert await ledger.app_net_positions() == {"QQQ": -100} and await clean() == []
    alpaca_buys_back(broker, 100)
    shares(broker, 0)
    await expiry.reconcile_pending_qqq_expiries(now=MORNING)
    assert (await store.get_session(EDGE, DAY))["status"] == "settled"
    assert await ledger.app_net_positions() == {} and await clean() == []


@pytest.mark.asyncio
async def test_a_fill_of_the_other_strategys_order_is_no_proof(broker):         # noqa: F811
    await held(broker, EDGE, ES, EL, tag=MAIN)
    worthless(broker, ES, EL)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER)
    assert (await store.get_session(EDGE, DAY))["status"] == "error"
    assert ["QQQ edge spread 2026-12-02 expiry needs" in m for _, m in broker["alerts"]] == [True]


@pytest.mark.asyncio
async def test_legs_waiting_for_the_brokers_booking_are_named_for_both(broker):       # noqa: F811
    await held(broker, MAIN, MS, ML)
    await held(broker, EDGE, ES, EL)
    assert await expiry.awaiting_booking(AFTER) == {MS: -1, ML: 1, ES: -1, EL: 1}


# --- delivered shares -------------------------------------------------------------------------------
async def both_deliver(state):
    await held(state, MAIN, MS, ML)
    await held(state, EDGE, ES, EL)
    assigned(state, MS, ML)
    assigned(state, ES, EL)
    shares(state, -200)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER)
    assert {k: x["status"] for k, x in (await rows()).items()} == {MAIN: "shares_open", EDGE: "shares_open"}
    assert await ledger.app_net_positions() == {"QQQ": -200}
    state["alerts"].clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("orders", [(200,), (100, 100), (150, 50)])
async def test_two_lots_of_one_day_are_booked_to_their_owners(broker, orders):       # noqa: F811
    await both_deliver(broker)
    lots = await expiry.delivered_shares()
    assert [(x["strategy_key"], x["quantity"]) for x in lots] == [(MAIN, -100), (EDGE, -100)]
    assert "2026-12-02 spread aren't" in lots[0]["message"] and "2026-12-02 QQQ edge spread aren't" in lots[1]["message"]
    alpaca_buys_back(broker, *orders)
    shares(broker, 0)
    await expiry.reconcile_pending_qqq_expiries(now=MORNING)
    r = await rows()
    assert {k: x["status"] for k, x in r.items()} == {MAIN: "settled", EDGE: "settled"}
    # sold short at the strike, bought back at 665, plus the options' own credit
    assert (r[MAIN]["realized_pnl"], r[EDGE]["realized_pnl"]) == (-180.0, 120.0)
    assert await ledger.app_net_positions() == {} and await clean() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bought, left, settled", [(100, -100, {MAIN}), (250, 50, set())])
async def test_a_total_that_doesnt_fit_books_only_what_is_certain(broker, bought, left, settled):    # noqa: F811
    await both_deliver(broker)
    alpaca_buys_back(broker, bought)
    shares(broker, left)
    await expiry.reconcile_pending_qqq_expiries(now=MORNING)
    assert {k for k, x in (await rows()).items() if x["status"] == "settled"} == settled
    warned = [m for _, m in broker["alerts"] if "needs reconciliation" in m]
    assert len(warned) == (0 if settled else 1)
    if settled:                                       # the other lot is still open, and counted
        assert await ledger.app_net_positions() == {"QQQ": -100} and await clean() == []


@pytest.mark.asyncio
async def test_lots_in_opposite_directions_are_refused(broker):               # noqa: F811
    await both_deliver(broker)
    async with base.session_scope() as db:
        lot = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == EDGE, TradeRecord.symbol == "QQQ"))).scalar_one()
        lot.side = "buy"
    alpaca_buys_back(broker, 200)
    await expiry.book_alpaca_share_liquidations(MORNING)
    assert {x["status"] for x in (await rows()).values()} == {"shares_open"}
    assert sorted(m.split(" 2026")[0] for _, m in broker["alerts"]) == ["QQQ edge spread", "QQQ spread"]
    assert all("offset each other" in m for _, m in broker["alerts"])


@pytest.mark.asyncio
async def test_a_refused_share_booking_is_alerted_on_the_day_that_caused_it(broker):    # noqa: F811
    """Both strategies have a row for that date."""
    await both_deliver(broker)
    async with base.session_scope() as db:
        row = (await db.execute(select(QqqSpreadSession).where(QqqSpreadSession.strategy_key == EDGE))).scalar_one()
        row.data = {**row.data, "expiry": {**row.data["expiry"], "stock_fills": [
            {"source": "alpaca_liquidation", "order_id": "x", "quantity": 500}]}}
        row.status = "settled"
    with pytest.raises(store.ShareLiquidationLedgerError) as err:
        await ledger.app_net_positions()
    assert (err.value.strategy_key, err.value.session_date) == (EDGE, DAY)
    await expiry.book_alpaca_share_liquidations(MORNING)
    assert [m.split(" 2026")[0] for _, m in broker["alerts"]] == ["QQQ edge spread"]


@pytest.mark.parametrize("key, name", [(expiry.KEY, "spread"), ("qqq_range_edge", "QQQ edge spread")])
@pytest.mark.parametrize("shares, do", [(100, "Sell"), (-100, "Buy back")])
def test_the_texts_about_delivered_shares_name_the_spread_and_the_right_side(key, name, shares, do):
    """A put spread delivers shares to sell, a call spread shares to buy back."""
    text = expiry._lot_message(shares, date(2026, 12, 21), expiry._spread({"strategy_key": key}),
                               store.shares_advice(shares, shares))
    assert text.startswith(f"{shares:+d} QQQ shares delivered by the 2026-12-21 {name} aren't booked as closed. ")
    assert f"{do} 100 in all at Alpaca" in text and "a trade by hand isn't booked yet" in text
    assert "Kill" not in text and "kill switch" not in text
