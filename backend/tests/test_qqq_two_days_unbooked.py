"""Main's spread is closed at Alpaca and that isn't booked: does it disturb range-edge, the same day
or the next? ``booked`` False is the app without part H: the close is never noticed."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import pytest_asyncio

from app.broker import ledger
from app.engine import recovery
from app.strategies.qqq_credit_spread import expiry, logic as L, store
from tests.qqq_two_day import DAY, EDGE, LEGS, MAIN, WHO, two_day

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
NXT = L.next_session_day(DAY)
NEXT_LEGS = {k: tuple(s.replace(f"{DAY:%y%m%d}", f"{NXT:%y%m%d}") for s in legs) for k, legs in LEGS.items()}


def close_by_hand(day, legs, prices=(0.50, 0.20)):
    now = day.clock.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for sym, side, px in zip(legs, ("buy", "sell"), prices):
        oid = f"hand-{sym}"
        day.alpaca.orders[oid] = {
            "id": oid, "client_order_id": f"web-{oid}", "order_class": "simple", "symbol": sym, "side": side,
            "qty": "1", "filled_qty": "0", "filled_avg_price": None, "limit_price": "0.30", "status": "new",
            "submitted_at": now, "created_at": now, "updated_at": now, "asset_class": "us_option", "type": "limit"}
        day.alpaca.fill(oid, 1, {sym: px})


@pytest_asyncio.fixture(params=[False, True], ids=["not booked", "booked"])
async def day(request, monkeypatch, tmp_path):
    try:
        from app.strategies.qqq_credit_spread import hand_closes
    except ImportError:                                  # a version without part H
        if request.param:
            pytest.skip("this version can't book it")
    else:
        if not request.param:
            async def never(*args, **kwargs):
                return "none"
            monkeypatch.setattr(hand_closes, "check_day", never)
    two = await two_day(monkeypatch, tmp_path)
    two.booked, two.recovery = request.param, []

    async def report(reason, issues):
        two.recovery.append(reason)
    monkeypatch.setattr(recovery, "_report_discrepancies", report)
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    yield two
    await two.stop()
    assert two.alpaca.problems == []


async def a_pass(day):
    await expiry.reconcile_pending_qqq_expiries(now=day.clock.now(timezone.utc))


async def restart_check(day) -> bool:
    """What a start of the app compares. Without part H it alerts every time; it blocks nothing."""
    day.recovery.clear()
    clean = await recovery.run_recovery()
    assert clean == (not day.recovery)
    return clean


async def end_of_day(day):
    """The 16:04 step, one after the other: in the app one waits a few seconds for the other's (one
    classification at a time), and the shared made-up clock can't move while one waits like that."""
    await day.until(16, 3)
    await day.stop()
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 16, 5, tzinfo=L.ET)
    for who in ("main", "edge"):
        await day.runners[who]().classify_once(DAY)


def next_day(day):
    """Both start as on any day, on the next day's prices and contracts."""
    shift = (NXT - DAY).days * 86_400_000
    day.clock.t = datetime(NXT.year, NXT.month, NXT.day, 10, 1, tzinfo=L.ET)
    day.start()
    for who, feed in day.feeds.items():
        feed.bars = [{**b, "time": b["time"] + shift} for b in feed.bars]
        feed.quotes = {new: feed.quotes[old] for old, new in zip(LEGS[WHO[who]], NEXT_LEGS[WHO[who]])}


async def test_range_edge_still_enters_the_same_day(day):
    day.start()
    prices, day.feeds["edge"].quotes = day.feeds["edge"].quotes, {}      # range-edge gets no price yet
    await day.until(10, 45)
    assert (await day.row("main"))["status"] == "open" and day.alpaca.ours("edge") == []
    close_by_hand(day, LEGS[MAIN])
    await a_pass(day)
    assert (await day.row("main"))["status"] == ("settled" if day.booked else "open")
    assert await restart_check(day) is day.booked
    day.feeds["edge"].quotes = prices
    await day.until(11, 30)
    edge = await day.row("edge")
    assert edge["status"] == "open" and edge["data"]["open_qty"] == 1, (edge["status"], edge["reason"])
    assert len(day.alpaca.ours("edge")) == 1 and len(day.alpaca.ours("main")) == 1
    net = await ledger.app_net_positions()
    assert {s: net.get(s) for s in LEGS[EDGE]} == dict(zip(LEGS[EDGE], (-1, 1)))
    assert {s: net.get(s) for s in LEGS[MAIN]} == dict(zip(LEGS[MAIN], (None, None) if day.booked else (-1, 1)))
    await end_of_day(day)                                  # each day ends by its own row
    day.alpaca.expire_spread("edge", "worthless")
    await day.next_morning()
    edge = await day.row("edge")
    assert edge["status"] == "settled"
    assert edge["realized_pnl"] == pytest.approx(edge["data"]["filled_credit"] * 100 - 0.08, abs=0.011)


async def test_both_enter_the_next_day(day):
    day.start()
    await day.until(14, 0)
    assert await day.status() == {"main": "open", "edge": "open"}
    close_by_hand(day, LEGS[MAIN])
    await a_pass(day)
    await end_of_day(day)
    day.alpaca.expire_spread("edge", "worthless")
    await day.next_morning()
    main, edge = await day.row("main"), await day.row("edge")
    assert edge["status"] == "settled"
    assert main["status"] == ("settled" if day.booked else "expiry_pending")
    assert await restart_check(day) is day.booked
    before = set(day.alpaca.orders)
    next_day(day)
    await day.clock.until(datetime(NXT.year, NXT.month, NXT.day, 11, 30, tzinfo=L.ET))
    for who in ("main", "edge"):
        row = await store.get_session(WHO[who], NXT)
        assert row and row["status"] == "open" and row["data"]["open_qty"] == 1, (who, row and row["reason"])
        sig = row["data"]["signal"]
        assert (sig["short_symbol"], sig["long_symbol"]) == NEXT_LEGS[WHO[who]]
    new = [o for i, o in day.alpaca.orders.items() if i not in before]
    assert len(new) == 2
    net = await ledger.app_net_positions()
    left = {} if day.booked else dict(zip(LEGS[MAIN], (-1, 1)))
    assert net == {**left, **{s: q for legs in NEXT_LEGS.values() for s, q in zip(legs, (-1, 1))}}
    old = await day.row("main")                           # the new day changed nothing in the old one
    assert (old["status"], old["realized_pnl"]) == (main["status"], main["realized_pnl"])
