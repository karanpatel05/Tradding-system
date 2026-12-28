"""Both QQQ spreads on one day, and the user closes one of them, or both, at Alpaca (part H, 2b).
Each day is judged and booked by itself; the other strategy's spread stays held and counted."""
from __future__ import annotations

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.broker import ledger
from app.db.base import session_scope
from app.db.models import LogEntry, TradeRecord
from app.strategies.qqq_credit_spread import expiry, hand_closes, logic as L
from tests.qqq_two_day import DAY, EDGE, LEGS, MAIN, WHO, two_day
from tests.test_qqq_closed_at_alpaca import by_hand

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
OTHER = {"main": "edge", "edge": "main"}
PRICES = {"main": (0.50, 0.20), "edge": (0.12, 0.05)}


@pytest_asyncio.fixture
async def day(monkeypatch, tmp_path):
    two = await two_day(monkeypatch, tmp_path)
    two.start()
    await two.until(14, 0)
    assert await two.status() == {"main": "open", "edge": "open"}
    yield two
    await two.stop()
    assert two.alpaca.problems == []


def trades(who):
    (short, long), (sp, lp) = LEGS[WHO[who]], PRICES[who]
    return (short, "buy", sp), (long, "sell", lp)


def ends_at(day, who, price):
    """QQQ's last minute of the day, as this strategy's feed shows it."""
    feed, last = day.feeds[who], datetime(DAY.year, DAY.month, DAY.day, 15, 59, tzinfo=L.ET).timestamp() * 1000
    assert any(b["time"] == last for b in feed.bars)
    feed.bars = [{**b, "close": price} if b["time"] == last else b for b in feed.bars]
    feed.spot_price = price


async def a_pass(day):
    from datetime import timezone
    await expiry.reconcile_pending_qqq_expiries(now=day.clock.now(timezone.utc))


async def booked(day, who):
    row = await day.row(who)
    assert row["status"] == "settled" and "closed at Alpaca" in row["reason"], row["reason"]
    sp, lp = PRICES[who]
    want = (row["data"]["filled_credit"] - (sp - lp)) * 100 - row["data"]["fees"]
    assert row["realized_pnl"] == pytest.approx(want, abs=0.011)
    async with session_scope() as db:
        legs = (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == WHO[who]))).scalars().all()
    assert sorted((t.symbol, t.status, t.exit_price) for t in legs) == sorted(
        (sym, "closed", px) for sym, px in zip(LEGS[WHO[who]], PRICES[who]))
    return row


async def held(day, who):
    row, (short, long) = await day.row(who), LEGS[WHO[who]]
    assert row["status"] == "open" and row["data"]["open_qty"] == 1 and "hand_close" not in row["data"]
    net = await ledger.app_net_positions()
    assert (net.get(short), net.get(long)) == (-1, 1)
    return row


@pytest.mark.parametrize("who", ["main", "edge"])
async def test_only_one_is_closed_and_the_other_stays_held(day, who):
    by_hand(day, *trades(who))
    await a_pass(day)
    first = await booked(day, who)
    await held(day, OTHER[who])
    assert set(await ledger.app_net_positions()) == set(LEGS[WHO[OTHER[who]]])
    said = [a for a in day.alerts if "closed at Alpaca" in a]
    assert len(said) == 1 and said[0].startswith(f"QQQ edge spread {DAY}" if who == "edge" else f"QQQ spread {DAY}")
    async with session_scope() as db:
        rows = (await db.execute(select(LogEntry).where(LogEntry.message == said[0]))).scalars().all()
    assert [r.strategy_key for r in rows if r.strategy_key] == [WHO[who]]
    sent = len(day.alpaca.orders)
    await day.until(16, 10)                                     # the other one's day ends as always
    day.alpaca.expire_spread(OTHER[who], "worthless")
    await day.next_morning()
    other = await day.row(OTHER[who])
    assert other["status"] == "settled" and other["realized_pnl"] == pytest.approx(
        other["data"]["filled_credit"] * 100 - 0.08, abs=0.011)
    assert (await booked(day, who))["realized_pnl"] == first["realized_pnl"]
    assert len(day.alpaca.orders) == sent and await ledger.app_net_positions() == {}


@pytest.mark.parametrize("one_order", [False, True])
async def test_both_are_closed(day, one_order):
    """Also as one order with four legs."""
    if one_order:
        by_hand(day, *trades("main"), *trades("edge"), one_order=True)
    else:
        by_hand(day, *trades("main"))
        by_hand(day, *trades("edge"))
    await a_pass(day)
    await booked(day, "main")
    await booked(day, "edge")
    assert await ledger.app_net_positions() == {}


@pytest.mark.parametrize("who", ["main", "edge"])
async def test_the_1604_step_books_only_the_closed_one(day, who):
    by_hand(day, *trades(who))
    await day.until(16, 10)
    await booked(day, who)
    assert (await day.row(OTHER[who]))["status"] == "expiry_pending"


@pytest.mark.parametrize("broken", ["main", "edge"])
async def test_a_failure_for_one_does_not_stop_the_other(day, broken, monkeypatch):
    by_hand(day, *trades("main"))
    by_hand(day, *trades("edge"))
    real = hand_closes.run_pass

    async def run(key, now):
        if key == WHO[broken]:
            raise RuntimeError("made up")
        await real(key, now)
    with monkeypatch.context() as m:
        m.setattr(hand_closes, "run_pass", run)
        await a_pass(day)
    await booked(day, OTHER[broken])
    assert (await day.row(broken))["status"] == "open"
    await a_pass(day)
    await booked(day, broken)


@pytest.mark.parametrize("who", ["main", "edge"])
async def test_a_part_marks_only_its_own_day_on_every_screen(day, who, monkeypatch):
    from app.services import journal, strategy_positions
    from app.services.unpriced import unpriced_days
    from app.strategies.registry import get_strategy
    by_hand(day, trades(who)[0])
    await a_pass(day)
    await held(day, OTHER[who])
    assert await unpriced_days(WHO[who]) == {DAY} and await unpriced_days(WHO[OTHER[who]]) == set()
    now = day.clock.now(L.ET)
    mine = await strategy_positions.tracked_holdings(get_strategy(WHO[who]), now)
    other = await strategy_positions.tracked_holdings(get_strategy(WHO[OTHER[who]]), now)
    assert mine["closed_outside"] and mine["realized_pnl"] is None and len(mine["positions"]) == 1
    assert "closed_outside" not in other and other["realized_pnl"] == 0 and len(other["positions"]) == 2
    cal = (await journal.get_calendar(DAY, DAY))[0]
    assert cal["unpriced_count"] == 1
    assert [(r["key"], r["pnl"]) for r in cal["by_strategy"]] == [(WHO[who], None)]


async def test_a_contract_both_traded_is_never_booked(day):
    """It can't happen by the entry rules; if it ever does, a person must look."""
    short, long = LEGS[MAIN]
    oid = by_hand(day, (long, "buy", 0.40))[0]
    day.alpaca.orders[oid]["client_order_id"] = f"tsys-{EDGE}-QQQ-made-up"
    by_hand(day, *trades("main"))
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 16, 5, tzinfo=L.ET)
    await hand_closes.check_day(MAIN, DAY, now=day.clock.now(), final=True)
    row = await day.row("main")
    assert row["status"] == "error" and "another strategy" in row["reason"] and row["realized_pnl"] is None


async def test_it_says_whose_days_it_covers():
    """Range-edge's switch reads the line as text; it must name every strategy whose days are kept."""
    from app.qqq_keys import QQQ_RECORD_KEYS
    lines = [x for x in open(hand_closes.__file__).read().splitlines() if x.startswith("BOOKS_CLOSES_FOR")]
    assert lines == ['BOOKS_CLOSES_FOR = ("qqq_credit_spread", "qqq_range_edge")']
    assert hand_closes.BOOKS_CLOSES_FOR == QQQ_RECORD_KEYS


@pytest.mark.parametrize("how", ["one leg left", "pin"])
async def test_a_day_without_a_figure_is_unpriced_until_it_is_booked(day, how):
    """Range-edge goes into its expiry with one leg, or with QQQ between its strikes; main has its
    provisional figure. No total may pass main's figure off as the whole day."""
    from app.services import journal, strategy_positions
    from app.services.unpriced import unpriced_days
    from app.strategies.registry import get_strategy

    async def look():
        cal, detail = (await journal.get_calendar(DAY, DAY))[0], await journal.get_day_detail(DAY)
        assert cal["by_strategy"] == detail["by_strategy"]
        assert cal["unpriced_count"] == detail["unpriced_count"]
        return cal, {r["key"]: (r["pnl"], r["unpriced_count"]) for r in cal["by_strategy"]}
    if how == "one leg left":
        await day.until(15, 46)
        oid = by_hand(day, (LEGS[EDGE][0], "buy", 0.16))[0]
        day.alpaca.orders[oid].update(origin="broker", broker_reason="options_expiration")
    else:
        await day.until(15, 0)
        ends_at(day, "edge", 647.5)
    await day.until(16, 10)
    row = await day.row("edge")
    assert row["status"] == "expiry_pending" and row["realized_pnl"] is None
    main = (await day.row("main"))["realized_pnl"]
    cal, rows = await look()
    assert rows == {MAIN: (main, 0), EDGE: (None, 1)}
    assert cal["realized_pnl"] == main and cal["unpriced_count"] == 1
    assert await unpriced_days(EDGE) == {DAY} and await unpriced_days(MAIN) == set()
    snap = await strategy_positions.tracked_holdings(get_strategy(EDGE), day.clock.now(L.ET))
    assert snap["realized_pnl"] is None and snap["unpriced_count"] == 1 and "closed_outside" not in snap
    if how == "pin":
        return
    day.alpaca.gone.add(LEGS[EDGE][1])                       # the long expires worthless
    day.alpaca.activities.append({"id": "exp-1", "activity_type": "OPEXP", "date": DAY.isoformat(),
                                  "symbol": LEGS[EDGE][1], "qty": "-1", "net_amount": "0",
                                  "status": "executed"})
    day.alpaca.expire_spread("main", "worthless")
    await day.next_morning()
    booked_edge = (await day.row("edge"))["realized_pnl"]
    assert booked_edge is not None
    cal, rows = await look()
    assert rows[EDGE] == (booked_edge, 0) and cal["unpriced_count"] == 0


async def every_figure(day) -> dict:
    from app.routers import strategies as R
    from app.services import journal, strategy_positions
    from app.strategies.registry import get_strategy
    out = {"calendar": await journal.get_calendar(DAY, DAY), "day": await journal.get_day_detail(DAY)}
    out["day"].pop("logs")
    for key in (MAIN, EDGE):
        strat = get_strategy(key)
        out[key] = (await strategy_positions.tracked_holdings(strat, day.clock.now(L.ET)),
                    await R._daily_rows(strat))
    return out


@pytest.mark.parametrize("when", ["holding", "after 16:04", "the next morning"])
async def test_an_ordinary_held_day_shows_exactly_what_it_did(day, when, monkeypatch):
    """The same with and without the rule for days that have no figure."""
    from app.services import unpriced
    if when != "holding":
        await day.until(16, 10)
    if when == "the next morning":
        day.alpaca.expire_spread("main", "worthless")
        day.alpaca.expire_spread("edge", "max_loss")
        await day.next_morning()
    now = await every_figure(day)

    async def none(key, today=None):
        return set()
    with monkeypatch.context() as m:
        m.setattr(unpriced, "unsettled_days", none)
        assert await every_figure(day) == now
    assert now["calendar"][0]["unpriced_count"] == 0


@pytest.mark.parametrize("ended", ["expiry_pending", "error", "open"])
async def test_a_day_that_is_never_booked_stays_unknown(day, ended):
    from datetime import timedelta

    from app.services import journal
    from app.strategies.qqq_credit_spread import store
    ends_at(day, "edge", 647.5)
    await day.until(16, 10)
    await day.stop()
    row = await day.row("edge")
    assert row["status"] == "expiry_pending" and row["realized_pnl"] is None
    if ended != "expiry_pending":
        row["status"], row["reason"] = ended, "position still open after the close"
        await store.save(row)
    for days in (1, 2, 30):                                    # nothing is ever posted
        day.clock.t = datetime(DAY.year, DAY.month, DAY.day, 12, 0, tzinfo=L.ET) + timedelta(days=days)
        await a_pass(day)
        cal = (await journal.get_calendar(DAY, DAY))[0]
        rows = {r["key"]: (r["pnl"], r["unpriced_count"]) for r in cal["by_strategy"]}
        assert rows[EDGE] == (None, 1) and cal["unpriced_count"] >= 1, (days, rows)


async def test_a_trade_that_still_runs_today_is_not_unknown(day):
    from app.services.unpriced import unsettled_days
    assert await unsettled_days(MAIN) == set() == await unsettled_days(EDGE)


@pytest.mark.parametrize("who", ["main", "edge"])
@pytest.mark.parametrize("shares", [False, True], ids=["no shares", "shares delivered"])
async def test_a_pin_has_its_result_after_the_booking(day, who, shares, monkeypatch):
    """Unknown in the evening. The next morning the options' result is there and the count is 0; with
    delivered shares the day then shows what it always did, the shares count when they are sold."""
    from app.services import journal, unpriced
    credit = {w: (await day.row(w))["data"]["filled_credit"] for w in WHO}
    await day.until(15, 0)
    ends_at(day, who, {"main": 649.5, "edge": 647.5}[who])
    await day.until(16, 10)
    row = await day.row(who)
    assert row["status"] == "expiry_pending" and row["realized_pnl"] is None
    cal = (await journal.get_calendar(DAY, DAY))[0]
    assert cal["unpriced_count"] == 1
    day.alpaca.expire_spread(who, "between" if shares else "worthless")
    day.alpaca.expire_spread(OTHER[who], "worthless")
    await day.next_morning()
    row = await day.row(who)
    assert row["status"] == ("shares_open" if shares else "settled"), row["reason"]
    now = await every_figure(day)
    cal, detail = now["calendar"][0], now["day"]
    want = {WHO[w]: round(credit[w] * 100 - 0.08, 2) for w in WHO}
    assert {r["key"]: r["pnl"] for r in cal["by_strategy"]} == pytest.approx(want, abs=0.011)
    assert cal["realized_pnl"] == detail["realized_pnl"] == pytest.approx(sum(want.values()), abs=0.021)
    assert cal["unpriced_count"] == detail["unpriced_count"] == 0
    assert await unpriced.unpriced_days(WHO[who]) == set()
    if not shares:
        assert row["realized_pnl"] == pytest.approx(want[WHO[who]], abs=0.011)

    async def none(key, today=None):
        return set()
    with monkeypatch.context() as m:                             # as without the new rule
        m.setattr(unpriced, "unsettled_days", none)
        assert await every_figure(day) == now
