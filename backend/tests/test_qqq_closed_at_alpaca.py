"""The user closes the app's QQQ spread at Alpaca: the day ends with its real result (part H).

Whole made-up days against the stand-in Alpaca. The entry sells at 0.73 and buys at 0.40."""
from __future__ import annotations

import asyncio
import itertools
from datetime import datetime

import pytest
from sqlalchemy import select

from app.broker import ledger
from app.db import base
from app.db.models import TradeRecord
from app.engine import trader_lock
from app.strategies.qqq_credit_spread import hand_closes, logic as L, store
from app.strategies.qqq_credit_spread.runner import QqqSpreadRunner
from tests.qqq_alpaca_day import DAY, KEY, LONG, SHORT, _utc, open_day

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ledger.reset_history_cache()
    monkeypatch.setattr(trader_lock, "is_observer", lambda: False)
    hand_closes._seen.clear()
    hand_closes._alerted.clear()


def by_hand(day, *legs, qty=1, one_order=False, fill=True):
    """The user's own orders at Alpaca: (symbol, side, price) each."""
    now, out = _utc(day.clock.now()), []

    def new(oid, **more):
        day.alpaca.orders[oid] = {
            "id": oid, "client_order_id": f"web-{oid}", "qty": str(qty), "filled_qty": "0",
            "filled_avg_price": None, "limit_price": "0.30", "status": "new", "submitted_at": now,
            "created_at": now, "updated_at": now, "filled_at": None, "asset_class": "us_option",
            "type": "limit", **more}
        out.append(oid)
    prices = {sym: px for sym, _, px in legs}
    if one_order:
        oid = f"hand-{next(_ids)}"
        new(oid, order_class="mleg", symbol="", side="", legs=[
            {"id": f"{oid}-{n}", "symbol": sym, "side": side, "qty": str(qty), "filled_qty": "0",
             "status": "new", "asset_class": "us_option"} for n, (sym, side, _) in enumerate(legs)])
    else:
        for sym, side, _ in legs:
            new(f"hand-{next(_ids)}", order_class="simple", symbol=sym, side=side)
    if fill:
        for oid in out:
            day.alpaca.fill(oid, qty, prices)
    return out


BUY, SELL = (SHORT, "buy", 0.50), (LONG, "sell", 0.20)


async def legs():
    async with base.session_scope() as s:
        return [(t.side, t.status, t.exit_price) for t in (await s.execute(
            select(TradeRecord).order_by(TradeRecord.id))).scalars()]


def go_to(day, hh, mm):
    day.clock.t = datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=L.ET)


def restart(day):
    r = day.runner
    day.runner = QqqSpreadRunner(KEY, r.p, r.feed, type(r.broker)(KEY), day.clock, store=store,
                                 alert_fn=r.alert_fn, log_fn=r.log_fn)
    ledger.reset_history_cache()
    hand_closes._seen.clear()
    hand_closes._alerted.clear()


async def settled(day, n=1):
    """The real result: sold for 0.33, bought back for 0.30, minus four contracts' fees each."""
    sess = await day.session()
    fee = round(sess["data"]["fees"], 2)
    assert sess["status"] == "settled" and "closed at Alpaca" in sess["reason"], sess["reason"]
    entry = sess["data"]["filled_credit"]
    assert sess["realized_pnl"] == pytest.approx(round((entry - 0.30) * 100 * n - fee, 2))
    assert await legs() == [("sell", "closed", 0.5), ("buy", "closed", 0.2)]
    assert await ledger.app_net_positions() == {} and day.alpaca.problems == []
    async with base.session_scope() as s:
        rows = (await s.execute(select(TradeRecord))).scalars().all()
    assert round(sum(t.pnl for t in rows), 2) == sess["realized_pnl"]
    return sess


@pytest.mark.parametrize("one_order", [False, True])
@pytest.mark.parametrize("n", [1, 3])
async def test_noticed_and_booked_while_the_app_runs(monkeypatch, tmp_path, one_order, n):
    day = await open_day(monkeypatch, tmp_path, qty=n)
    await day.until(14, 0)
    assert await day.session() and (await day.session())["data"]["open_qty"] == n
    by_hand(day, BUY, SELL, qty=n, one_order=one_order)
    await day.expiry_pass()
    before = await settled(day, n)
    await day.until(16, 10)                                    # the worker's old copy changes nothing
    await day.next_morning()
    after = await day.session()
    for name in ("status", "reason", "realized_pnl"):
        assert after[name] == before[name]
    assert len([a for a in day.alerts if "closed at Alpaca" in a]) == 1
    assert not [a for a in day.alerts if "PIN" in a or "held to expiry" in a or "External" in a]


@pytest.mark.parametrize("at", [(11, 0), (15, 46), (15, 59)])
async def test_the_1604_step_books_it_when_no_pass_ran(monkeypatch, tmp_path, at):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(*at)
    by_hand(day, BUY, SELL)
    await day.until(16, 10)
    await settled(day)


@pytest.mark.parametrize("evening", [False, True])
async def test_the_app_was_off(monkeypatch, tmp_path, evening):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(11, 0)
    go_to(day, 14, 0)
    by_hand(day, BUY, SELL)
    restart(day)
    if evening:
        go_to(day, 17, 10)
        await day.runner.classify_once(DAY)
        await settled(day)
    else:
        await day.next_morning()
        sess = await day.session()
        assert sess["status"] in ("open", "settled")
        await day.expiry_pass()
        await settled(day)


async def test_a_day_already_classified_as_held_is_corrected(monkeypatch, tmp_path):
    """Alpaca shows the fill only after the 16:04 step."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(16, 10)
    held = await day.session()
    assert held["status"] == "expiry_pending" and held["realized_pnl"] is not None
    by_hand(day, BUY, SELL)
    await day.expiry_pass()
    sess = await settled(day)
    assert sess["data"]["provisional_pnl"]["status"] == "superseded"


async def test_a_failed_read_means_try_again(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    by_hand(day, BUY, SELL)
    real, n = ledger.request, [0]

    async def down(method, path, **kw):
        if path == "/v2/orders":
            n[0] += 1
            raise ledger.AlpacaError(503, "down")
        return await real(method, path, **kw)
    with monkeypatch.context() as m:
        m.setattr(ledger, "request", down)
        await day.expiry_pass()
        go_to(day, 16, 5)
        assert await day.runner.classify_once(DAY) == "retry"
    assert n[0] and (await day.session())["status"] == "open"
    assert await day.runner.classify_once(DAY) == "settled"
    await settled(day)


CASES = {
    "only the short": ([BUY], 1), "only the long": ([SELL], 1),
    "a part": ([BUY, SELL], 3), "no price": ([BUY, SELL], 1),
    "the user's own trade too": ([BUY, SELL, (LONG, "buy", 0.10)], 1)}


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("seen_by_day", [False, True])
async def test_the_rest_is_shown_but_never_booked(monkeypatch, tmp_path, case, seen_by_day):
    trades, held = CASES[case]
    day = await open_day(monkeypatch, tmp_path, qty=held)
    await day.until(14, 0)
    ids = by_hand(day, *trades)
    if case == "no price":
        day.alpaca.orders[ids[0]]["filled_avg_price"] = None
    if seen_by_day:
        await day.expiry_pass()
        sess = await day.session()
        assert sess["status"] == "open" and sess["realized_pnl"] is None
        assert hand_closes.shown(KEY, DAY, sess["status"], sess["reason"], sess["data"]) == {
            "closed_outside": True, "closed_outside_booked": False}
        assert len(day.alerts) and ("NO LONGER PROTECTED" in day.alerts[-1]) == (case == "only the long")
    await day.until(16, 10)
    for _ in range(2):
        sess = await day.session()
        assert sess["status"] == "error" and sess["reason"].startswith(hand_closes.NOT_BOOKED)
        assert sess["realized_pnl"] is None
        assert [s for _, s, _ in await legs()] == ["open", "open"]
        await day.next_morning()
    assert len([a for a in day.alerts if hand_closes.NOT_BOOKED in a]) == 1, day.alerts
    left = [a for a in day.alerts if "may be delivered" in a]
    # told during the day: a second alert after the close; otherwise both in one
    said = [a for a in day.alerts if hand_closes.NOT_BOOKED in a or "may be delivered" in a]
    assert len(said) == 1 + (seen_by_day and bool(left)), said
    want = {"only the short": "short 0 / long 1", "only the long": "short 1 / long 0",
            "a part": "short 2 / long 2", "the user's own trade too": "isn't clear"}.get(case)
    assert len(left) == (want is not None) and (not left or want in left[0]), left


async def test_the_second_leg_follows_later_and_then_it_is_booked(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    by_hand(day, BUY)
    await day.expiry_pass()
    assert (await day.session())["status"] == "open"
    by_hand(day, SELL)
    await day.expiry_pass()
    await settled(day)


async def test_an_order_that_still_works_is_waited_for(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    by_hand(day, BUY)
    oid = by_hand(day, SELL, fill=False)[0]
    await day.expiry_pass()
    assert (await day.session())["status"] == "open" and not day.alerts[1:]
    day.alpaca.fill(oid, 1, {LONG: 0.20})
    await day.expiry_pass()
    await settled(day)


async def test_a_stale_copy_never_undoes_the_booking(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    copy = await day.session()
    by_hand(day, BUY, SELL)
    await day.expiry_pass()
    booked = await settled(day)
    copy["data"]["last_resort"] = {"at": "x"}
    await store.save(copy)
    assert (await day.session())["data"] == booked["data"]
    assert await store.book_hand_close(copy, {"short": 9.0, "long": 0.0, "qty": 1, "orders": [],
                                              "at": day.clock.now()}, day.clock.now()) is None
    await settled(day)


async def test_alpacas_own_close_and_a_held_spread_are_as_before(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 45)
    day.alpaca.liquidate(0.50, 0.20)
    await day.expiry_pass()
    await day.until(16, 10)
    sess = await day.session()
    assert sess["status"] == "closed" and "hand_close" not in sess["data"]


@pytest.mark.parametrize("who", ["Alpaca too", "the app too"])
async def test_a_spread_closed_twice_is_not_booked(monkeypatch, tmp_path, who):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 45)
    by_hand(day, BUY, SELL)
    if who == "Alpaca too":
        day.alpaca.liquidate(0.50, 0.20)
    else:
        oid = by_hand(day, SELL)[0]
        day.alpaca.orders[oid]["client_order_id"] = "tsys-qqq_credit_spread-QQQ-again"
    go_to(day, 16, 5)                                   # the contracts' last session is over
    await hand_closes.check_day(KEY, DAY, now=day.clock.now(), final=True)
    sess = await day.session()
    assert sess["status"] == "error" and sess["reason"].startswith(hand_closes.NOT_BOOKED)
    assert sess["realized_pnl"] is None


async def test_a_row_that_changed_meanwhile_is_not_booked(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    copy = await day.session()
    changed = await day.session()
    changed["data"]["open_qty"] = 2
    await store.save(changed)
    closes = {"short": 0.5, "long": 0.2, "qty": 1, "orders": [], "at": day.clock.now()}
    assert await store.book_hand_close(copy, closes, day.clock.now()) is None
    assert not await store.mark_hand_close(copy, "x", {})
    assert await legs() == [("sell", "open", None), ("buy", "open", None)]
    assert (await day.session())["status"] == "open"


@pytest.mark.parametrize("what", ["working", "unknown"])
async def test_nothing_is_booked_while_an_order_of_the_app_is_not_settled(monkeypatch, tmp_path, what):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    if what == "working":
        oid = by_hand(day, (LONG, "buy", 0.40), fill=False)[0]
        day.alpaca.orders[oid]["client_order_id"] = "tsys-qqq_credit_spread-QQQ-late"
    else:
        sess = await day.session()
        sess["data"]["unsettled"] = [{"ref": "qqq_credit_spread-QQQ-late", "id": None}]
        await store.save(sess)
    by_hand(day, BUY, SELL)
    check = lambda **kw: hand_closes.check_day(KEY, DAY, now=day.clock.now(), **kw)
    assert await check() == "wait"
    assert (await day.session())["status"] == "open"
    assert await legs() == [("sell", "open", None), ("buy", "open", None)]
    go_to(day, 16, 5)
    assert await check(final=True) == "wait"
    go_to(day, 16, 31)                                    # then it is no longer waited for
    assert await check(final=True) == "noted"
    sess = await day.session()
    assert sess["status"] == "error" and sess["realized_pnl"] is None


async def test_the_app_is_back_only_the_next_morning(monkeypatch, tmp_path):
    """The start books it at once: no alert that the spread is still held."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(11, 0)
    by_hand(day, BUY, SELL)
    restart(day)
    nxt = L.next_session_day(DAY)
    day.clock.t = datetime(nxt.year, nxt.month, nxt.day, 9, 0, tzinfo=L.ET)
    for old in await store.unresolved_before(KEY, nxt):
        await day.runner._resolve_stale(old)
    await settled(day)
    assert not [a for a in day.alerts if "still shows legs" in a]


async def test_the_five_minute_pass_books_it_during_the_1604_step(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(15, 59)
    by_hand(day, BUY, SELL)
    go_to(day, 16, 5)
    real = type(day.runner.broker).closed_by_hand

    async def later(self, key, at, now):
        await day.expiry_pass()
        await real(self, key, at, now)
        return "none"
    monkeypatch.setattr(type(day.runner.broker), "closed_by_hand", later)
    monkeypatch.setattr(type(day.runner), "_mark_flat", None)          # must not get that far
    assert await day.runner.classify_once(DAY) == "settled"
    await settled(day)


# --- what the screens say ---------------------------------------------------------------------------
async def screens(day) -> dict:
    from app.routers import strategies
    from app.services import journal, strategy_directory, strategy_positions
    from app.strategies.registry import get_strategy
    strat = get_strategy(KEY)
    as_of = day.clock.now(L.ET)
    snap = await strategy_positions.tracked_holdings(strat, as_of)
    counts = strategy_directory.holdings_block(snap)
    cal = [d for d in await journal.get_calendar(DAY, DAY) if d["date"] == DAY.isoformat()][0]
    detail = await journal.get_day_detail(DAY)
    rows, _ = await strategies._daily_rows(strat)
    return {"legs": [(p["side"], p["quantity"]) for p in snap["positions"]],
            "open_legs": counts["open_legs"],
            "live": (snap["realized_pnl"], snap["unpriced_count"]),
            "calendar": (cal["realized_pnl"], cal["unpriced_count"]),
            "by_strategy": [(r["key"], r["pnl"], r["unpriced_count"]) for r in cal["by_strategy"]],
            "detail": (detail["realized_pnl"], detail["unpriced_count"]),
            "row": (rows[DAY.isoformat()]["pnl"], rows[DAY.isoformat()]["unpriced_count"]),
            "live_flags": {k: v for k, v in snap.items() if k.startswith("closed_outside")},
            "session": {k: v for k, v in (await strategy_directory.held_of(strat, DAY)).items()
                        if k.startswith("closed_outside")}}


@pytest.mark.parametrize("case", ["only the short", "a part", "no price"])
async def test_every_screen_agrees_on_a_day_that_is_not_booked(monkeypatch, tmp_path, case):
    trades, held = CASES[case]
    day = await open_day(monkeypatch, tmp_path, qty=held)
    await day.until(14, 0)
    ids = by_hand(day, *trades)
    if case == "no price":
        day.alpaca.orders[ids[0]]["filled_avg_price"] = None
    await day.expiry_pass()
    legs_left = {"only the short": [("long", 1)], "a part": [("short", 2), ("long", 2)],
                 "no price": []}[case]
    unknown, mark = (None, 1), {"closed_outside": True, "closed_outside_booked": False}
    for when in ("during the day", "after 16:04"):
        if when == "after 16:04":
            await day.until(16, 10)
            hand_closes._seen.clear()                              # as after a restart
            go_to(day, 16, 10)                       # the worker already sleeps to the next day
        said = await screens(day)
        assert said["legs"] == (legs_left if when == "during the day" else []), said
        assert said["open_legs"] == len(said["legs"])
        for name in ("live", "calendar", "detail", "row"):
            assert said[name] == unknown, (when, name, said)
        assert said["by_strategy"] == [(KEY, None, 1)]
        assert said["live_flags"] == said["session"] == mark


async def test_every_screen_shows_the_booked_result(monkeypatch, tmp_path):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    before = await screens_before(day)
    assert before["legs"] == [("short", 1), ("long", 1)] and before["session"] == {}
    by_hand(day, BUY, SELL)
    await day.expiry_pass()
    pnl = (await settled(day))["realized_pnl"]
    said = await screens(day)
    assert said["legs"] == [] and said["open_legs"] == 0
    for name in ("live", "calendar", "detail", "row"):
        assert said[name] == (pnl, 0), (name, said)
    assert said["live_flags"] == said["session"] == {"closed_outside": True}


async def screens_before(day) -> dict:
    from app.services import strategy_directory, strategy_positions
    from app.strategies.registry import get_strategy
    strat = get_strategy(KEY)
    snap = await strategy_positions.tracked_holdings(strat, day.clock.now(L.ET))
    return {"legs": [(p["side"], p["quantity"]) for p in snap["positions"]],
            "session": {k: v for k, v in (await strategy_directory.held_of(strat, DAY)).items()
                        if k.startswith("closed_outside")}}


@pytest.mark.parametrize("trades", [[BUY, SELL], [BUY]])
async def test_the_journal_names_it_under_the_days_own_strategy(monkeypatch, tmp_path, trades):
    from app.db.models import LogEntry
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    by_hand(day, *trades)
    for _ in range(2):
        await day.expiry_pass()
    async with base.session_scope() as s:
        rows = [(r.strategy_key, r.message) for r in (await s.execute(select(LogEntry))).scalars()
                if "closed at Alpaca" in r.message]
    assert len(rows) == 1 and rows[0][0] == KEY and rows[0][1] in day.alerts
    assert rows[0][1].startswith(f"QQQ spread {DAY}: closed at Alpaca")


# --- the rest of the day, and an interrupted entry -----------------------------------------------------
@pytest.mark.parametrize("then", ["goes on", "restart", "pause and start"])
async def test_no_second_entry_that_day(monkeypatch, tmp_path, then):
    from app.db.models import StrategyState
    from app.services import strategy_controls
    from app.strategies.registry import get_strategy
    day = await open_day(monkeypatch, tmp_path)
    await day.until(11, 0)
    by_hand(day, BUY, SELL)
    await day.expiry_pass()
    booked, sent = await settled(day), set(day.alpaca.orders)
    if then == "pause and start":
        await strategy_controls.pause(get_strategy(KEY))
        async with base.session_scope() as s:
            state = await s.get(StrategyState, KEY)
            assert state.status != "scanning"
            state.status = "scanning"
    if then != "goes on":
        go_to(day, 11, 10)
        restart(day)
        await day.runner.startup()
    await day.until(15, 5)
    assert set(day.alpaca.orders) == sent
    after = await day.session()
    assert (after["status"], after["realized_pnl"]) == ("settled", booked["realized_pnl"])


@pytest.mark.parametrize("n", [1, 3])
@pytest.mark.parametrize("back", ["11:00", "17:10", "next morning"])
async def test_an_interrupted_entry_then_closed_by_hand(monkeypatch, tmp_path, back, n):
    """The app stopped right after sending; fix 1 (#292) recovers the day's fills. ``back``: when the
    app runs again. At 11:00 it is before the user closes at 14:00."""
    day = await open_day(monkeypatch, tmp_path, qty=n)
    worker = asyncio.ensure_future(day.until(11, 0))
    while not day.alpaca.orders:
        await day.clock.sleep(0)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert (await day.session())["status"] == "entering"
    restart(day)
    if back == "11:00":
        go_to(day, 11, 0)
        await day.runner.startup()
        await day.until(14, 0)
        assert (await day.session())["status"] == "open"
        by_hand(day, BUY, SELL, qty=n)
    else:
        go_to(day, 14, 0)
        by_hand(day, BUY, SELL, qty=n)
        if back == "17:10":
            go_to(day, 17, 10)
            await day.runner.startup()
            await day.runner.classify_once(DAY)
        else:
            nxt = L.next_session_day(DAY)
            day.clock.t = datetime(nxt.year, nxt.month, nxt.day, 9, 0, tzinfo=L.ET)
            await day.runner.startup()
            for old in await store.unresolved_before(KEY, nxt):
                await day.runner._resolve_stale(old)
    for _ in range(2):
        await day.expiry_pass()
    sess = await settled(day, n)
    assert sess["data"]["fees"] == pytest.approx(0.16 * n) and sess["data"]["hand_close"]["qty"] == n
    assert len([a for a in day.alerts if "closed at Alpaca" in a]) == 1


@pytest.mark.parametrize("closed", [True, False])
async def test_the_apps_own_entry_without_a_time_at_alpaca(monkeypatch, tmp_path, closed):
    """With a close by hand the day must not pass as held; without one it is an ordinary held day."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(14, 0)
    entry, = day.alpaca.orders.values()
    for part in (entry, *entry["legs"]):
        for name in ("filled_at", "updated_at"):
            part.pop(name, None)
    if closed:
        by_hand(day, BUY, SELL)
        await day.expiry_pass()
        assert (await day.session())["status"] == "open"
        assert any("no fill time" in a for a in day.alerts)
    await day.until(16, 10)
    sess = await day.session()
    if closed:
        assert sess["status"] == "error" and sess["reason"].startswith(hand_closes.NOT_BOOKED)
        assert sess["realized_pnl"] is None
    else:
        assert sess["status"] == "expiry_pending" and "hand_close" not in sess["data"]


async def test_a_fill_during_the_check_means_look_again(monkeypatch, tmp_path):
    """The second leg fills after the orders were read and before the account is asked."""
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    by_hand(day, BUY)
    real, sold = hand_closes._account, []

    async def account(short, long):
        out = await real(short, long)
        if not sold:
            sold.append(by_hand(day, SELL))
        return out
    monkeypatch.setattr(hand_closes, "_account", account)
    assert await hand_closes.check_day(KEY, DAY, now=day.clock.now()) == "wait"
    assert (await day.session())["status"] == "open" and "closed at Alpaca" not in " ".join(day.alerts)
    await day.expiry_pass()
    await settled(day)


@pytest.mark.parametrize("side", ["sell", "buy"])
async def test_a_day_whose_records_are_not_both_open_is_left_alone(monkeypatch, tmp_path, side):
    day = await open_day(monkeypatch, tmp_path)
    await day.until(13, 0)
    async with base.session_scope() as s:
        for t in (await s.execute(select(TradeRecord))).scalars():
            if t.side == side:
                t.status = "closed"
    before = await day.session()
    by_hand(day, BUY, SELL)
    assert await hand_closes.check_day(KEY, DAY, now=day.clock.now()) == "none"
    after = await day.session()
    assert (after["status"], after["data"]) == (before["status"], before["data"])
