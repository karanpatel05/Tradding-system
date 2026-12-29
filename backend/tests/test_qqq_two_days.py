"""Both QQQ spreads on one made-up day (ADR-0032): range-edge enters by the rules, each keeps to
its own contracts and records, and main sends exactly what it sends without range-edge."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.broker import ledger
from app.db.base import session_scope
from app.db.models import QqqSpreadSession, TradeRecord
from app.strategies.qqq_credit_spread.logic import first_hour_signal, occ_symbol
from tests.qqq_two_day import E_LONG, E_SHORT, EDGE, LEGS, MAIN, two_day
from tests.test_qqq_spread_runner import LONG, PLAN, SHORT, day_bars

pytestmark = pytest.mark.usefixtures("armed")


async def mains_requests(tmp_path, script, **kw) -> list[tuple]:
    """The same day without range-edge."""
    with pytest.MonkeyPatch.context() as m:
        folder = tmp_path / "alone"
        folder.mkdir()
        day = await two_day(m, folder, who=("main",), **{k: v for k, v in kw.items() if k != "edge"})
        try:
            await script(day, False)
        finally:
            await day.stop()
        assert day.alpaca.problems == []
        return day.requests("main")


@pytest.fixture
def both(monkeypatch, tmp_path):
    """Runs a script with both, then without range-edge, and compares main's requests."""
    async def go(script, **kw):
        day = await two_day(monkeypatch, tmp_path, **kw)
        try:
            await script(day, True)
        finally:
            await day.stop()
        assert day.alpaca.problems == []
        for who, legs in ((MAIN, {SHORT, LONG}), (EDGE, {E_SHORT, E_LONG})):
            used = {x["symbol"] for o in day.alpaca.orders.values() if who in o["client_order_id"] for x in o.get("legs") or [o]}
            assert used <= legs | {"QQQ"}, who                 # never the other's contracts
        day.check_history_starts()
        with_edge = day.requests("main")
        alone = await mains_requests(tmp_path, script, **kw)
        diff = [(i, a, b) for i, (a, b) in enumerate(zip(with_edge, alone)) if a != b][:2]
        assert not diff and len(with_edge) == len(alone), (len(with_edge), len(alone), diff)
        return day
    return go


def entered(day, who):
    return [o["submitted_at"][11:19] for o in day.alpaca.ours(who)]


@pytest.mark.asyncio
async def test_main_fills_at_once_and_range_edge_follows(both):
    async def script(day, _both):
        day.start()
        await day.until(10, 40)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"}
    main, edge = day.alpaca.ours("main"), day.alpaca.ours("edge")
    assert len(main) == len(edge) == 1 and edge[0]["submitted_at"] > main[0]["filled_at"]
    assert day.alerts == []


# --- main isn't finished yet ------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("power, follows", [(10_000.0, "10:31"), (150.0, "10:45")])
async def test_while_main_still_works_its_order(both, power, follows):
    """With money for both range-edge goes from 10:31 on; with money for one it waits for main."""
    async def script(day, _both):
        day.alpaca.power = lambda: power if not day.alpaca.ours("main") or any(
            o["status"] == "new" for o in day.alpaca.ours("main")) else 10_000.0
        day.start()
        await day.until(10, 45)
        for o in day.alpaca.ours("main"):
            if o["status"] == "new":
                day.alpaca.fill(o["id"], 1, {SHORT: 0.74, LONG: 0.40})
        await day.until(10, 50)
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"}
    assert [at[:5] for at in entered(day, "edge")] == [_utc(follows)]


def _utc(et: str) -> str:
    return f"{int(et[:2]) + 5}:{et[3:]}"


@pytest.mark.asyncio
async def test_money_that_goes_away_leaves_its_working_order_alone(both):
    """Its price moves while main re-prices and the money is gone: no cancel, no new order."""
    async def script(day, with_edge):
        day.start()
        await day.until(10, 32)
        sent = len(day.alpaca.ours("edge"))
        day.alpaca.power = lambda: 20.0
        if with_edge:
            day.feeds["edge"].quotes[E_SHORT] = {"bid": 0.20, "ask": 0.23, "mid": 0.215}
        await day.until(10, 40)
        if with_edge:
            assert len(day.alpaca.ours("edge")) == sent and day.alpaca.ours("edge")[-1]["status"] == "new"
        day.alpaca.power = lambda: 10_000.0
        await day.until(10, 41)
        if with_edge:
            assert len(day.alpaca.ours("edge")) == sent + 1
            assert [o["status"] for o in day.alpaca.ours("edge")][-2:] == ["canceled", "new"]
    await both(script, main=("rest",), edge=("rest",))


# --- main doesn't trade -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_main_paused_before_its_entry_never_started_or_off(both):
    """Nobody but range-edge: it works main's strike out itself, after main can't start any more."""
    async def script(day, with_edge):
        if with_edge:
            day.start("edge")
        await day.until(11, 0)
    day = await both(script)
    assert await day.status() == {"main": None, "edge": "open"}
    assert entered(day, "edge")[0][:5] == _utc("10:40")


@pytest.mark.asyncio
async def test_the_first_hours_last_price_is_only_used_once_it_is_settled(monkeypatch, tmp_path):
    """Main's day ends at 10:30:00 without strikes (its cap is 0), so range-edge reads the first hour
    itself. Until 10:30:20 the 10:29 price is still one of a falling hour, which would sell calls."""
    day = await two_day(monkeypatch, tmp_path, who=("edge",))
    async with session_scope() as db:
        db.add(QqqSpreadSession(strategy_key=MAIN, session_date=PLAN.day, status="skipped", data={}))
    try:
        day.start()
        await day.until(10, 29)
        feed, last = day.feeds["edge"], int((PLAN.entry - timedelta(minutes=1)).timestamp() * 1000)
        real = feed.minute_bars

        async def moving(start, end):
            bars = [dict(b) for b in await real(start, end)]
            for b in bars:
                if b["time"] == last and day.clock.now() < PLAN.entry + timedelta(seconds=20):
                    b.update(close=640.0, low=640.0)
            return bars
        feed.minute_bars = moving
        await day.until(10, 45)
        row = await day.row("edge")
        assert row["status"] == "open" and row["data"]["signal"]["right"] == "P"
        assert entered(day, "edge")[0] >= _utc("10:31")
    finally:
        await day.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mains, reads", [
    ("fills", False), ("works its order", False), ("is paused with an order", False),
    ("never starts", True), ("is paused at once", True), ("ends without strikes", True)])
async def test_range_edge_reads_the_first_hour_only_when_main_sends_no_order_any_more(
        monkeypatch, tmp_path, mains, reads):
    """That read may replace the shared price connection, so main must have no order working then
    and send none after it."""
    who = ("edge",) if mains in ("never starts", "ends without strikes") else ("main", "edge")
    day = await two_day(monkeypatch, tmp_path, who=who, main=("fill",) if mains == "fills" else ("rest",))
    if mains == "ends without strikes":
        async with session_scope() as db:
            db.add(QqqSpreadSession(strategy_key=MAIN, session_date=PLAN.day, status="skipped", data={}))
    at, make = [], day.runners["edge"]

    def noted():
        r = make()
        real = r.feed.minute_bars

        async def minute_bars(start, end):
            at.append((day.clock.now(), [o["id"] for o in day.alpaca.ours("main") if o["status"] == "new"]))
            return await real(start, end)
        r.feed.minute_bars = minute_bars
        return r
    day.runners["edge"] = noted
    try:
        day.start()
        await day.until(10, 30, 5)
        if mains == "is paused at once":
            day.paused.add("main")
            await day.stop("main")
        await day.until(10, 33)
        if mains == "is paused with an order":
            assert day.alpaca.ours("main")[-1]["status"] == "new"
            day.paused.add("main")
        await day.until(11, 0)
        assert bool(at) is reads and all(not working for _, working in at)
        assert not reads or day.alpaca.ours("main") == []
    finally:
        await day.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("signal_saved", [False, True])
async def test_main_paused_at_once_and_started_again_after_its_time(both, signal_saved):
    """Paused at 10:30:05, before it waits for anything, and on again at 10:45: range-edge has its
    trade, and main's late day is saved as missed. A signal left on that day changes nothing."""
    async def script(day, with_edge):
        day.start()
        await day.until(10, 30, 5)
        day.paused.add("main")
        await day.stop("main")
        if signal_saved:
            async with session_scope() as db:
                row = (await db.execute(select(QqqSpreadSession).where(
                    QqqSpreadSession.strategy_key == MAIN))).scalar_one()
                assert row.status == "pending" and not row.data.get("entry_waiting")
                old = first_hour_signal([b for b in day_bars() if b["time"] < PLAN.entry.timestamp() * 1000], PLAN)[0]
                row.data = {**row.data, "sized_qty": 1, "signal": {
                    **old.to_dict(), "right": "C", "short_strike": 652.0, "long_strike": 653.0,
                    "short_symbol": occ_symbol(PLAN.day, "C", 652.0), "long_symbol": occ_symbol(PLAN.day, "C", 653.0)}}
        await day.until(10, 45)
        day.paused.discard("main")
        day.start("main")
        await day.until(11, 0)
    day = await both(script)
    assert await day.status() == {"main": "missed", "edge": "open"}
    assert (len(day.alpaca.ours("main")), len(day.alpaca.ours("edge"))) == (0, 1)
    assert (await day.row("edge"))["data"]["signal"]["right"] == "P"


@pytest.mark.asyncio
async def test_main_ends_without_an_order(both):
    """Its quotes never come clean. While it is pending its strikes could change, so range-edge
    waits with it. It ends a second before range-edge's own last chance, which it takes."""
    async def script(day, _both):
        day.start()
        for f in day.feeds.values():
            if SHORT in f.quotes:
                f.quotes = {}
        await day.until(11, 1)
    day = await both(script, last_entry="11:00")
    assert await day.status() == {"main": "skipped", "edge": "open"} and day.alpaca.ours("main") == []
    assert entered(day, "edge") == ["15:59:44"]


@pytest.mark.asyncio
async def test_the_late_entry_when_main_gives_up_is_over_at_the_last_entry_time(both):
    """The user wants a trade every trading day, so range-edge takes its last chance. Its order
    doesn't fill: never two at once, none from the last entry time on, and it ends cancelled."""
    async def script(day, _both):
        day.start()
        for f in day.feeds.values():
            if SHORT in f.quotes:
                f.quotes = {}
        await day.until(11, 5)
    day = await both(script, last_entry="11:00", edge=("rest",))
    assert await day.status() == {"main": "skipped", "edge": "skipped"} and day.alpaca.ours("main") == []
    sent = day.alpaca.ours("edge")
    assert entered(day, "edge")[0] == "15:59:44" and entered(day, "edge")[-1] < "16:00:00"
    assert {o["status"] for o in sent} == {"canceled"}
    moves = [m for w, _, m, *_ in day.alpaca.seen if w == "edge" and m in ("POST", "DELETE")]
    assert moves == ["POST", "DELETE"] * len(sent)
    after = [path for w, at, m, path, *_ in day.alpaca.seen if w == "edge" and m == "GET" and path.endswith(sent[-1]["id"])]
    assert after, "the cancel was never confirmed"


# --- refused, limited, lost ---------------------------------------------------------------------------
REFUSED = httpx.Response(422, json={"message": "insufficient options buying power"})
LIMITED = httpx.Response(429, json={"message": "rate limit exceeded"})


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
@pytest.mark.parametrize("what, ends, sent", [("refused", "skipped", 0), ("limited", "open", 1), ("lost", "open", 1)])
async def test_an_order_that_goes_wrong_stays_ones_own_matter(both, who, what, ends, sent):
    async def script(day, _both):
        if what != "lost":
            day.alpaca.refuse[who] = [REFUSED if what == "refused" else LIMITED]
        day.start()
        await day.until(10, 45)
    day = await both(script, **({who: ("lost",)} if what == "lost" else {}))
    other = "edge" if who == "main" else "main"
    assert await day.status() == {who: ends, other: "open"}
    assert (len(day.alpaca.ours(who)), len(day.alpaca.ours(other))) == (sent, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [2, 5, 12])
@pytest.mark.parametrize("then", ["goes on", "is paused", "ends", "restarts", "restarts, no time saved"])
async def test_a_lost_order_that_lands_late_is_never_joined_by_a_second_one(monkeypatch, tmp_path, late, then):
    """The reply to range-edge's first order is lost, and the order shows up at Alpaca only ``late``
    seconds later. Meanwhile the account can't be read, range-edge is paused, its entry
    ends, or the app restarts within a second."""
    day = await two_day(monkeypatch, tmp_path, **({"last_entry": "10:35"} if then == "ends" else {}))
    post, lost = type(day.alpaca)._post, []

    def lose(req):
        name = json.loads(req.content)["client_order_id"]
        if EDGE not in name:
            return post(day.alpaca, req)
        if not lost or name == lost[0][0] and not day.alpaca.ours("edge"):
            if not lost:
                lost.append((name, day.clock.now(), req))
            return httpx.Response(504, json={"message": "gateway timeout"})
        if name in [o["client_order_id"] for o in day.alpaca.ours("edge")]:
            return httpx.Response(422, json={"message": "client_order_id must be unique"})
        return post(day.alpaca, req)
    monkeypatch.setattr(day.alpaca, "_post", lose)
    power = day.facts.buying_power

    async def unread():
        if lost and (then == "ends" or day.clock.now() < lost[0][1] + timedelta(seconds=20)):
            raise OSError("Alpaca can't be read")
        return await power()
    day.facts.buying_power = unread
    try:
        day.start()
        while not lost:
            await day.clock.until(day.clock.now() + timedelta(seconds=0.25))
        if then == "is paused":
            day.paused.add("edge")
        if then.startswith("restarts"):
            await day.clock.until(lost[0][1] + timedelta(seconds=0.5))
            await day.stop("edge")
            u, = (await day.row("edge"))["data"]["unsettled"]
            assert u["sent_at"][:19] == lost[0][1].astimezone(PLAN.entry.tzinfo).isoformat()[:19]
            if "no time" in then:
                async with session_scope() as db:
                    saved = (await db.execute(select(QqqSpreadSession).where(
                        QqqSpreadSession.strategy_key == EDGE))).scalar_one()
                    saved.data = {**saved.data, "unsettled": [{k: v for k, v in u.items() if k != "sent_at"}]}
            await day.clock.until(lost[0][1] + timedelta(seconds=1))
            day.start("edge")
        await day.clock.until(lost[0][1] + timedelta(seconds=late))
        assert post(day.alpaca, lost[0][2]).status_code == 200            # now it is there
        await day.until(10, 40)
        assert len(day.alpaca.ours("edge")) == 1, "a second order beside the first"
        row = await day.row("edge")
        assert row["status"] == "open" and row["data"]["open_qty"] == 1 and not row["data"]["unsettled"]
        assert (await day.row("main"))["status"] == "open"
    finally:
        await day.stop()


# --- Pause and restarts -------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [{"main"}, {"edge"}, {"main", "edge"}])
async def test_a_pause_stops_only_the_one_that_is_paused(both, pause):
    async def script(day, _both):
        day.start()
        await day.until(10, 33)
        day.paused |= pause
        await day.until(10, 34)
        for who in ("main", "edge"):
            if day.alpaca.ours(who):
                assert day.alpaca.ours(who)[-1]["status"] == ("canceled" if who in pause else "new")
        for o in list(day.alpaca.orders.values()):
            if o["status"] == "new":
                net = float(abs(float(o["limit_price"])))
                day.alpaca.fill(o["id"], 1, dict(zip([x["symbol"] for x in o["legs"]], (0.40 + net, 0.40))))
        await day.until(10, 40)
    day = await both(script, main=("rest",), edge=("rest",))
    assert await day.status() == {w: "skipped" if w in pause else "open" for w in ("main", "edge")}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["main", "edge"])
@pytest.mark.parametrize("at", [(10, 30, 10), (10, 30, 40), (10, 32, 0), (11, 0, 0)])
async def test_a_restart_of_either_at_any_stage_sends_nothing_twice(both, who, at):
    async def script(day, with_edge):
        day.start()
        await day.until(*at)
        if who == "main" or with_edge:
            await day.stop(who)
            await day.until(*at[:2], at[2] + 5)
            day.start(who)
        await day.until(11, 10)
    day = await both(script)
    for w in ("main", "edge"):
        assert (await day.row(w))["status"] == "open" and len(day.alpaca.ours(w)) == 1


@pytest.mark.asyncio
async def test_a_restart_while_range_edge_waits_for_main(both):
    async def script(day, with_edge):
        day.alpaca.power = lambda: 150.0
        day.start()
        await day.until(10, 50)
        if with_edge:
            assert (await day.row("edge"))["data"]["entry_waiting"]["kind"] == "gate"
            await day.stop("edge")
            await day.until(10, 52)
            day.start("edge")
        await day.until(11, 0)
        day.alpaca.fill(day.alpaca.ours("main")[-1]["id"], 1, {SHORT: 0.74, LONG: 0.40})
        await day.until(11, 5)
    day = await both(script, main=("rest",))
    assert await day.status() == {"main": "open", "edge": "open"} and entered(day, "edge")[0][:5] == _utc("11:00")


# --- the limit for both -------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("limit, edge, reason", [
    ((True, 1), "skipped", "the main spread uses 1"), ((True, 2), "open", None), ((True, None), "open", None),
    ((False, None), "skipped", "can't be read")])
async def test_the_limit_for_both_only_ever_limits_range_edge(both, limit, edge, reason):
    async def script(day, _both):
        day.facts.limit = limit
        day.start()
        await day.until(11, 1)
    day = await both(script, last_entry="11:00")
    got = await day.row("edge")
    assert got["status"] == edge and (reason is None or reason in got["reason"])
    assert (await day.row("main"))["status"] == "open"


# --- the end of the day and the next morning ------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("main_ends, edge_ends", [
    ("worthless", "worthless"), ("max_loss", "worthless"), ("max_loss", "max_loss"), ("between", "worthless"),
    ("max_loss", "between"), ("between", "between")])
async def test_each_ending_is_booked_to_its_own_strategy(both, main_ends, edge_ends):
    spot = {"worthless": 652.0, "max_loss": 646.0, "between": 649.5}

    async def script(day, with_edge):
        day.start()
        await day.until(15, 0)
        for who, how in (("main", main_ends), ("edge", edge_ends)):
            if who in day.feeds:
                day.feeds[who].spot_price = spot[how] if who == "main" or how != "between" else 647.5
        await day.until(16, 6)
        await day.stop()
        day.alpaca.expire_spread("main", main_ends)
        if with_edge:
            day.alpaca.expire_spread("edge", edge_ends)
        await day.next_morning()
    day = await both(script)
    want = {"worthless": ("settled", 0), "max_loss": ("settled", 0), "between": ("shares_open", 100)}
    for who, how in (("main", main_ends), ("edge", edge_ends)):
        r = await day.row(who)
        assert (r["status"], r["data"]["expiry"]["shares"]) == want[how], (who, r["reason"])
        credit = r["data"]["filled_credit"]
        if how != "between":
            assert r["realized_pnl"] == pytest.approx((credit - (how == "max_loss")) * 100 - 0.08, abs=0.02)
    told = [m for m in day.alerts if m.startswith("Delivered")]
    lots = 100 * [main_ends, edge_ends].count("between")
    named = [f"Delivered +100 QQQ shares from the {PLAN.day} {name}. " for name, how in (
        ("spread", main_ends), ("QQQ edge spread", edge_ends)) if how == "between"]
    assert sorted(named) == sorted(n for n in named for m in told if m.startswith(n)) and len(told) == len(named)
    if told:                                             # the last one knows all of the account's shares
        assert f"Sell {lots} in all at Alpaca" in told[-1]
        assert all("check Alpaca before you buy or sell any" in m for m in told[:-1])
    async with session_scope() as db:
        rows = (await db.execute(select(TradeRecord.strategy_key, TradeRecord.symbol, TradeRecord.status))).all()
    assert {(k, s) for k, s, _ in rows if s != "QQQ"} == {(k, s) for k, legs in LEGS.items() for s in legs}
    assert {k for k, s, _ in rows if s == "QQQ"} == {k for k, how in ((MAIN, main_ends), (EDGE, edge_ends)) if how == "between"}
    assert await ledger.app_net_positions() == ({"QQQ": lots} if lots else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["main", "edge"])
async def test_a_spread_alpaca_closes_early_leaves_the_other_alone(both, gone):
    async def script(day, with_edge):
        day.start()
        await day.until(15, 46)
        if gone == "main" or with_edge:
            import tests.qqq_alpaca_day as one
            names = one.SHORT, one.LONG
            one.SHORT, one.LONG = LEGS[MAIN if gone == "main" else EDGE]
            day.alpaca.liquidate(0.10, 0.04)
            one.SHORT, one.LONG = names
        await day.until(16, 6)
    day = await both(script)
    other = "edge" if gone == "main" else "main"
    assert (await day.row(gone))["status"] == "closed" and (await day.row(other))["status"] == "expiry_pending"
    assert not [o for o in day.alpaca.ours(other) if o["status"] != "filled"]


@pytest.mark.asyncio
async def test_a_price_feed_that_is_down_until_eleven(both):
    async def script(day, _both):
        day.start()
        kept = {w: dict(f.quotes) for w, f in day.feeds.items()}
        for f in day.feeds.values():
            f.quotes = {}
        await day.until(11, 0)
        assert day.alpaca.orders == {}
        for w, f in day.feeds.items():
            f.quotes = kept[w]
        await day.until(11, 5)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"}
    assert day.alpaca.ours("main")[0]["submitted_at"] <= day.alpaca.ours("edge")[0]["submitted_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_price, own, moved", [(648.40, 648, 0), (649.50, 649, 1), (650.20, 650, 2)])
async def test_strikes_that_would_overlap_move_out_and_never_share_a_contract(both, first_price, own, moved):
    async def script(day, _both):
        day.start()
        await day.until(10, 40)
    day = await both(script, first_price=first_price)
    assert await day.status() == {"main": "open", "edge": "open"}
    main, edge = (await day.row("main"))["data"]["signal"], (await day.row("edge"))["data"]
    assert (main["short_strike"], edge["signal"]["short_strike"], edge["moved_by"]) == (650, 648, moved)
    assert edge["signal"]["short_strike"] + moved == own


@pytest.mark.asyncio
async def test_a_database_that_fails_at_half_past_ten(both, monkeypatch):
    """Range-edge can't read main's day for a while: it waits. Main isn't touched by that."""
    async def script(day, _both):
        real = day.facts.main_day

        async def main_day(d):
            if day.clock.now() < PLAN.entry + timedelta(minutes=4):
                raise OSError("database is locked")
            return await real(d)
        day.facts.main_day = main_day
        day.start()
        await day.until(10, 40)
    day = await both(script)
    assert await day.status() == {"main": "open", "edge": "open"} and entered(day, "edge")[0][:5] == _utc("10:34")


@pytest.mark.asyncio
async def test_both_closed_early_by_alpaca_are_each_booked(both):
    async def script(day, with_edge):
        day.start()
        await day.until(15, 46)
        import tests.qqq_alpaca_day as one
        names = one.SHORT, one.LONG
        for key in (MAIN, EDGE) if with_edge else (MAIN,):
            one.SHORT, one.LONG = LEGS[key]
            day.alpaca.liquidate(0.10, 0.04)
        one.SHORT, one.LONG = names
        await day.until(16, 6)
    day = await both(script)
    assert await day.status() == {"main": "closed", "edge": "closed"}
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_the_history_check_can_fail(monkeypatch, tmp_path):
    """It reads something, and a start that is too late is noticed."""
    day = await two_day(monkeypatch, tmp_path)
    try:
        day.start()
        await day.until(15, 46)
        assert day.check_history_starts() > 0
        monkeypatch.setattr(ledger, "_REFETCH_MARGIN", timedelta(hours=1))
        await day.until(16, 6)
        with pytest.raises(AssertionError):
            day.check_history_starts()
    finally:
        await day.stop()
