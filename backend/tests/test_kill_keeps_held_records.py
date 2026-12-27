"""The kill switch before the close must not hide a QQQ leg Alpaca may still hold.

Driven through the real kill route at 14:00 ET with one 663/664 call spread open. A leg's
record closes only when the app's own ledger proves the leg gone; it stays open while
Alpaca can't be read, refused the close, or hasn't filled it. A fill that lands later
closes the record from the +60 s re-check, the five-minute pass or the next start."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.broker import alpaca_client as ac
from app.broker import ledger
from app.engine import kill_followup as kf
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_awaiting_expiry import _at
from tests.test_qqq_expiry import (AFTER_DEC2, C663, C664, DEC2, KEY, _fill, _nta, _session,
                                   _trades)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("armed")        # these press Kill (ADR-0029)

AT_1400 = datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc)


class Exchange:
    """The broker double plus order entry. ``fill``: contracts filled at once per leg
    symbol (default: all), ``mode``: "ok", "refuse" (422) or "down" (every request)."""

    def __init__(self, state, read):
        self.state, self.read = state, read
        self.mode, self.fill, self.sent = "ok", {}, []

    async def request(self, method, path, *, params=None, json=None, **kw):
        if self.mode == "down":
            raise ac.AlpacaError(503, "unavailable")
        if method == "GET":
            return await self.read(method, path, params=params, json=json, **kw)
        if method == "DELETE":
            self.state["orders"][path.rsplit("/", 1)[-1]]["status"] = "canceled"
            return None
        self.sent.append((json["symbol"], json["side"], int(json["qty"])))
        if self.mode == "refuse":
            raise ac.AlpacaError(422, "made-up refusal")
        oid, qty = f"k{len(self.sent)}", int(json["qty"])
        self.state["orders"][oid] = {
            "id": oid, "client_order_id": json["client_order_id"], "symbol": json["symbol"],
            "side": json["side"], "order_class": "simple",
            "asset_class": "us_equity" if json["symbol"] == "QQQ" else "us_option",
            "qty": str(qty), "legs": None, "submitted_at": ledger._now().isoformat()}
        self.land(oid, min(qty, self.fill.get(json["symbol"], qty)))
        return {"id": oid, "status": "accepted"}

    def land(self, oid, filled):
        o = self.state["orders"][oid]
        o.update(filled_qty=str(filled), filled_avg_price="0.5" if filled else None,
                 filled_at=ledger._now().isoformat() if filled else None,
                 status="filled" if filled == int(o["qty"]) else
                 "partially_filled" if filled else "new")


@pytest_asyncio.fixture
async def x(broker, monkeypatch):  # noqa: F811
    ex = Exchange(broker, ac.request)
    monkeypatch.setattr(ac, "request", ex.request)
    monkeypatch.setattr(ledger, "request", ex.request)
    monkeypatch.setattr("app.broker.orders._CANCEL_WAIT", 0)
    _clock(monkeypatch, AT_1400)

    async def not_yet():
        return 0
    # These tests are about the records; the prices are in test_kill_prices.py.
    monkeypatch.setattr("app.engine.kill_prices.book_kill_prices", not_yet)
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    strat = QqqCreditSpreadStrategy()
    monkeypatch.setattr(kf, "_hooks", lambda: [strat])       # the real K1 hook (conftest: none)
    kf.reset_state()
    yield ex
    kf.reset_state()


def _clock(monkeypatch, now):
    from app.services import strategy_summary
    from app.strategies.qqq_credit_spread import logic as L
    from app.strategies.qqq_credit_spread import runner
    _at(monkeypatch, now)
    monkeypatch.setattr(strategy_summary, "today_et", lambda *a: now.astimezone(L.ET).date())
    monkeypatch.setattr(runner.RealClock, "now", lambda self: now.astimezone(L.ET))
    from app.routers import dashboard
    monkeypatch.setattr(dashboard, "_now_et", lambda: now.astimezone(L.ET))


async def _spread(x, qty=1, status="scanning"):
    """The day's spread as the runner holds it at 14:00, and the running strategy's row."""
    from app.db import base
    from app.db.models import StrategyState, TradeRecord
    sess = await _session(x.state, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                          status="open", reason=None)
    entry = x.state["orders"][sess["data"]["entry_order"]["order_ids"][0]]
    for o in [entry, *entry["legs"]]:
        o["filled_qty"] = str(qty)
    for a in x.state["activities"]:
        a["qty"] = str(qty)
    sess["data"].update(quantity=qty, entry_quantity=qty, open_qty=qty, closes=[],
                        final_close=None, after_close_alerted=False)
    await store.save(sess)
    async with base.session_scope() as db:
        for tid in sess["data"]["trade_ids"].values():
            tr = await db.get(TradeRecord, tid)
            tr.quantity, tr.entry_time = float(qty), AT_1400 - timedelta(hours=3, minutes=30)
        await db.merge(StrategyState(key=KEY, name="QQQ", status=status))
    x.state["positions"] = [
        {"symbol": C663, "qty": str(-qty), "side": "short", "asset_class": "us_option"},
        {"symbol": C664, "qty": str(qty), "side": "long", "asset_class": "us_option"}]
    return await store.get_session(KEY, DEC2)


async def _kill():
    from app.routers import dashboard
    return await dashboard.kill_switch()


async def _restart(monkeypatch):
    """What the next start does with the records: startup recovery, then which workers resume."""
    from app import main
    from app.engine import recovery
    from app.engine.manager import engine_manager
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    started = []

    async def start(key, coro):
        coro.close()
        started.append(key)
    monkeypatch.setattr(engine_manager, "start_worker", start)
    clean = await recovery.run_recovery()
    await main._resume_active_workers()
    assert KEY not in started                            # the kill still holds
    return clean


async def _records():
    return {t.symbol: (t.status, t.quantity, t.pnl) for t in await _trades()}


OPEN, CLOSED = ("open", 1.0, None), ("closed", 1.0, None)


@pytest.mark.asyncio
async def test_a_alpaca_unreachable_keeps_both_records_open(x, monkeypatch):
    await _spread(x)
    x.mode = "down"
    out = await _kill()
    assert out["fully_flat"] is False and out["trades_closed"] == 0
    assert await _records() == {C663: OPEN, C664: OPEN}
    await kf.second_pass(0)                              # +60 s, still down: kept, alerted
    assert await _records() == {C663: OPEN, C664: OPEN}
    assert any("kill switch" in m for _, m in x.state["alerts"])
    assert await _restart(monkeypatch) is False          # still down: alerted, kept
    assert await _records() == {C663: OPEN, C664: OPEN}
    x.mode = "ok"
    assert await _restart(monkeypatch) is True           # back: the records match Alpaca


@pytest.mark.asyncio
async def test_a_refused_close_keeps_both_records_open(x):
    await _spread(x)
    x.mode = "refuse"
    out = await _kill()
    assert out["fully_flat"] is False and out["trades_closed"] == 0
    assert await _records() == {C663: OPEN, C664: OPEN}


@pytest.mark.asyncio
async def test_b_a_close_still_working_keeps_the_records_until_it_fills(x):
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    out = await _kill()
    assert len(x.sent) == 2 and out["fully_flat"] is False and out["trades_closed"] == 0
    assert await _records() == {C663: OPEN, C664: OPEN}
    x.land("k1", 1)                                      # one leg fills within the minute
    await kf.second_pass(0)
    assert await _records() == {C663: CLOSED, C664: OPEN}
    x.land("k2", 1)                                      # the other one minutes later
    await expiry.reconcile_pending_qqq_expiries(now=AT_1400 + timedelta(minutes=5))
    assert await _records() == {C663: CLOSED, C664: CLOSED}
    assert len(x.sent) == 2                              # the re-checks never send


@pytest.mark.asyncio
async def test_b_a_restart_keeps_a_held_leg_and_closes_a_filled_one(x, monkeypatch):
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    await _kill()
    assert await _restart(monkeypatch) is True           # records and Alpaca agree
    assert await _records() == {C663: OPEN, C664: OPEN}
    x.land("k1", 1)
    x.land("k2", 1)
    x.state["positions"] = []
    assert await _restart(monkeypatch) is True           # closed before the comparison
    assert await _records() == {C663: CLOSED, C664: CLOSED}


@pytest.mark.asyncio
async def test_c_one_leg_closed_keeps_only_the_held_leg(x):
    await _spread(x)
    x.fill = {C664: 0}
    out = await _kill()
    assert out["fully_flat"] is False and out["trades_closed"] == 1
    assert await _records() == {C663: CLOSED, C664: OPEN}


@pytest.mark.asyncio
async def test_c_part_of_a_leg_closed_keeps_its_record_open(x, monkeypatch):
    await _spread(x, qty=3)
    x.fill = {C663: 2, C664: 1}
    out = await _kill()
    assert out["fully_flat"] is False and out["trades_closed"] == 0
    assert await _records() == {C663: ("open", 3.0, None), C664: ("open", 3.0, None)}
    x.state["positions"][0]["qty"], x.state["positions"][1]["qty"] = "-1", "2"
    x.state["alerts"].clear()
    assert await _restart(monkeypatch) is False          # the size differs: alerted, kept
    assert any("vs local" in m for _, m in x.state["alerts"])


@pytest.mark.asyncio
async def test_d_a_kill_that_closes_everything_is_unchanged(x):
    await _spread(x)
    out = await _kill()
    assert x.sent == [(C663, "buy", 1), (C664, "sell", 1)]
    assert out["fully_flat"] is True and out["trades_closed"] == 2
    assert await _records() == {C663: CLOSED, C664: CLOSED}


@pytest.mark.asyncio
async def test_an_order_never_sent_still_closes_its_record(x):
    from app.db import base
    from app.db.models import TradeRecord
    async with base.session_scope() as db:
        db.add(TradeRecord(strategy_key=KEY, symbol=C663, side="sell", quantity=1.0,
                           entry_price=1.0, status="open", transmitted=False))
    x.mode = "down"
    assert (await _kill())["trades_closed"] == 1


# --- what the re-check must leave alone ---------------------------------------------
async def _flat_behind_the_records(x, status):
    """Both legs flat in the ledger while their records are still open."""
    sess = await _spread(x, status=status)
    x.state["orders"]["c"] = {**x.state["orders"]["open-1202"], "id": "c",
                              "client_order_id": ac.tag("c"), "legs": [
        {"id": "c-s", "symbol": C663, "side": "buy", "filled_qty": "1", "status": "filled"},
        {"id": "c-l", "symbol": C664, "side": "sell", "filled_qty": "1", "status": "filled"}]}
    return sess


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["scanning", "exiting", "paused", "stopped"])
async def test_the_recheck_only_touches_a_stopped_strategy(x, status):
    """A strategy that isn't stopped books its own close, at its price."""
    from app.engine.kill_records import close_flat_records
    await _flat_behind_the_records(x, status)
    assert len(await close_flat_records()) == (2 if status == "stopped" else 0)


@pytest.mark.asyncio
async def test_the_recheck_leaves_a_running_worker_alone(x):
    from app.engine.kill_records import close_flat_records
    from app.engine.manager import engine_manager
    await _flat_behind_the_records(x, "stopped")
    task = asyncio.ensure_future(asyncio.sleep(60))
    engine_manager._tasks[KEY] = task
    try:
        assert len(await close_flat_records()) == 0
    finally:
        engine_manager._tasks.pop(KEY, None)
        task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("close_unsettled", [{"id": "c", "state": "unknown"}]), ("close_blocked", {"id": "c"})])
async def test_the_recheck_leaves_the_strategys_own_unbooked_close(x, field, value):
    """The strategy's own close is booked at its fill price; closing the record first
    would lose that price."""
    from app.engine.kill_records import close_flat_records
    sess = await _flat_behind_the_records(x, "stopped")
    sess["data"][field] = value
    await store.save(sess)
    assert len(await close_flat_records()) == 0


@pytest.mark.asyncio
async def test_the_recheck_keeps_everything_when_alpaca_cant_be_read(x):
    from app.engine.kill_records import close_flat_records
    await _flat_behind_the_records(x, "stopped")
    x.mode = "down"
    assert len(await close_flat_records()) == 0
    assert await _records() == {C663: OPEN, C664: OPEN}


def _other_order(oid, symbol, side):
    return {"id": oid, "client_order_id": ac.tag(oid), "symbol": symbol, "side": side,
            "order_class": "simple", "asset_class": "us_option", "qty": "1", "filled_qty": "1",
            "status": "filled", "legs": None}


# What Alpaca returned instead of the full history: the entry order is missing from each.
WITHOUT_THE_ENTRY = {
    "nothing at all": [],
    "only another day's orders": [_other_order("o1", "QQQ261201C00660000", "sell"),
                                  _other_order("o2", "QQQ261201C00660000", "buy")],
    "only the closes": [_other_order("c1", C663, "buy"), _other_order("c2", C664, "sell")]}


@pytest.mark.asyncio
@pytest.mark.parametrize("history", WITHOUT_THE_ENTRY.values(), ids=WITHOUT_THE_ENTRY)
async def test_a_history_without_the_entry_never_closes_a_record_at_the_kill(x, history):
    await _spread(x)
    x.state["orders"].clear()
    x.state["orders"].update({o["id"]: o for o in history})
    assert (await _kill())["trades_closed"] == 0
    assert await _records() == {C663: OPEN, C664: OPEN}


@pytest.mark.asyncio
@pytest.mark.parametrize("history", WITHOUT_THE_ENTRY.values(), ids=WITHOUT_THE_ENTRY)
async def test_a_history_without_the_entry_never_closes_a_record_at_the_recheck(x, history):
    """The same two filled legs close as soon as the full history is back."""
    from app.engine.kill_records import close_flat_records
    await _flat_behind_the_records(x, "stopped")
    full = dict(x.state["orders"])
    x.state["orders"].clear()
    x.state["orders"].update({o["id"]: o for o in history})
    ledger._history.clear()                              # a fresh process's first read
    assert len(await close_flat_records()) == 0
    assert await _records() == {C663: OPEN, C664: OPEN}
    x.state["orders"].clear()
    x.state["orders"].update(full)
    ledger._history.clear()
    assert len(await close_flat_records()) == 2


@pytest.mark.asyncio
async def test_a_late_close_is_alerted_once_with_an_unknown_price(x):
    from app.engine.kill_records import recheck
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    await _kill()
    x.land("k1", 1)
    x.land("k2", 1)
    x.state["alerts"].clear()
    assert await recheck() == 2
    assert await recheck() == 0
    await asyncio.gather(*list(kf._bg))
    msgs = [m for _, m in x.state["alerts"]]
    assert len(msgs) == 1 and "price unknown" in msgs[0]
    assert C663 in msgs[0] and C664 in msgs[0]


# --- the expiry booking after a partial kill --------------------------------------------
async def _open_trades() -> int:
    from sqlalchemy import select
    from app.db import base
    from app.db.models import TradeRecord
    async with base.session_scope() as s:
        return len((await s.execute(select(TradeRecord.id).where(
            TradeRecord.status == "open"))).all())


@pytest.mark.asyncio
async def test_a_leg_the_kill_closed_unpriced_is_never_booked_as_half_a_spread(x, monkeypatch):
    """The short was bought back by the kill (no known price on its record), the long
    expired: the long's record closes and leaves the ledger, but the day's P&L is unknown,
    never the long's alone. Nothing stays open to block the app."""
    await _spread(x)
    x.fill = {C664: 0}
    await _kill()
    x.state["orders"]["k2"]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    x.state["positions"] = []
    x.state["activities"] += [_fill("f-k1", C663, "k1", "buy", DEC2),
                              _nta("OPEXP", C664, -1, "exp", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] is None
    assert "P&L unknown" in row["reason"]
    assert row["data"]["pnl_unknown"] == {"leg": "short", "known": -40.0}
    assert await _open_trades() == 0 and await ledger.app_net_positions() == {}
    assert len([m for _, m in x.state["alerts"] if "no exit price" in m]) == 1


@pytest.mark.asyncio
async def test_a_spread_the_kill_could_not_close_is_booked_at_expiry(x, monkeypatch):
    """On main the records were closed at the kill, so the day could never be booked."""
    await _spread(x)
    x.mode = "refuse"
    await _kill()
    x.mode = "ok"
    _clock(monkeypatch, AFTER_DEC2)
    x.state["positions"] = []
    x.state["activities"] += [_nta("OPEXP", C663, 1, "e1", DEC2),
                              _nta("OPEXP", C664, -1, "e2", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] == 40.0


@pytest.mark.asyncio
async def test_a_partly_closed_leg_is_alerted_not_booked_at_expiry(x, monkeypatch):
    await _spread(x, qty=3)
    x.fill = {C663: 2, C664: 2}
    await _kill()
    for oid in ("k1", "k2"):
        x.state["orders"][oid]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    x.state["positions"] = []
    k1, k2 = (_fill("f1", C663, "k1", "buy", DEC2), _fill("f2", C664, "k2", "sell", DEC2))
    x.state["activities"] += [{**k1, "qty": "2"}, {**k2, "qty": "2"},
                              _nta("OPEXP", C663, 1, "e1", DEC2),
                              _nta("OPEXP", C664, -1, "e2", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "open" and row["realized_pnl"] is None
    assert {t.status for t in await _trades()} == {"closed"}      # expired, and alerted
    await asyncio.gather(*list(kf._bg))
    text = " | ".join(m for _, m in x.state["alerts"])
    assert "needs reconciliation" in text and "no longer held at Alpaca" in text


@pytest.mark.asyncio
async def test_a_partly_closed_leg_stays_open_while_the_account_still_lists_it(x, monkeypatch):
    await _spread(x, qty=3)
    x.fill = {C663: 2, C664: 2}
    await _kill()
    for oid in ("k1", "k2"):
        x.state["orders"][oid]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    assert {t.status for t in await _trades()} == {"open"}


# --- Alpaca's own 15:45 liquidation, then a kill before the bell ----------------------
AT_1550 = datetime(2026, 12, 2, 20, 50, tzinfo=timezone.utc)


def _liquidate(x, *legs):
    from tests.test_qqq_short_only_liquidation import _broker_close
    x.state["orders"]["open-1202"]["filled_at"] = "2026-12-02T15:30:29Z"
    for leg in x.state["orders"]["open-1202"]["legs"]:
        leg["filled_at"] = "2026-12-02T15:30:29Z"
    liq = _broker_close("liq", [(sym, side, 1, px) for sym, side, px in legs])
    for o in [liq, *liq["legs"]]:
        o["filled_at"] = "2026-12-02T20:45:06Z"
    x.state["orders"]["liq"] = liq
    gone = {sym for sym, _, _ in legs}
    x.state["positions"] = [p for p in x.state["positions"] if p["symbol"] not in gone]


@pytest.mark.asyncio
async def test_a_kill_after_alpaca_took_one_leg_leaves_no_phantom_record(x, monkeypatch):
    """Alpaca bought back the short, the kill sold the long: all flat. The day can't be
    booked from one leg, so the short's record is not kept for the expiry booking."""
    await _spread(x)
    _clock(monkeypatch, AT_1550)
    _liquidate(x, (C663, "buy", 0.30))
    out = await _kill()
    assert x.sent == [(C664, "sell", 1)] and out["fully_flat"] is True
    assert out["trades_closed"] == 2                     # as before this change
    assert await _records() == {C663: CLOSED, C664: CLOSED}


@pytest.mark.asyncio
async def test_a_kill_after_alpaca_took_both_legs_keeps_them_for_the_real_price(x, monkeypatch):
    await _spread(x)
    _clock(monkeypatch, AT_1550)
    _liquidate(x, (C663, "buy", 0.30), (C664, "sell", 0.10))
    out = await _kill()
    assert x.sent == [] and out["fully_flat"] is True and out["trades_closed"] == 0
    await kf.second_pass(0)
    assert await _records() == {C663: OPEN, C664: OPEN}
    _clock(monkeypatch, AFTER_DEC2)
    x.state["activities"] += [_fill("l1", C663, "liq-0", "buy", DEC2),
                              _fill("l2", C664, "liq-1", "sell", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] == 20.0     # +50 - 30


# --- several contracts: parts closed by Alpaca, by the app and by the kill (QQQ LIVE) ----
def _positions(x, short, long):
    rows = [(C663, -short, "short"), (C664, long, "long")]
    x.state["positions"] = [{"symbol": sym, "qty": str(q), "side": side,
                             "asset_class": "us_option"} for sym, q, side in rows if q]


def _sweep(x, oid, legs, at):
    """Alpaca's own close: [(symbol, side, qty, price)]."""
    from tests.test_qqq_short_only_liquidation import _broker_close
    liq = _broker_close(oid, legs)
    for o in [liq, *liq["legs"]]:
        o["filled_at"] = at
    x.state["orders"][oid] = liq


async def _booked_sweep(x):
    """3 spreads; at 15:45 Alpaca liquidated one and the runner booked it."""
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    await _spread(x, qty=3)
    _liquidate(x, (C663, "buy", 0.30), (C664, "sell", 0.10))
    _positions(x, 2, 2)
    sess = await store.get_session(KEY, DEC2)
    r = QqqCreditSpreadStrategy().build_runner()
    assert await r._book_broker_liquidation(sess, *r._syms(sess), ledger_open=2)
    assert {t.quantity for t in await _trades()} == {2.0}


async def _booked_own_close(x):
    """3 spreads; the app's own close filled one, booked at its price."""
    sess = await _spread(x, qty=3)
    own = {**x.state["orders"]["open-1202"], "id": "own", "client_order_id": ac.tag(f"{KEY}-own"),
           "filled_qty": "1", "legs": [
               {"id": "own-s", "symbol": C663, "side": "buy", "filled_qty": "1",
                "filled_avg_price": "0.3", "status": "filled"},
               {"id": "own-l", "symbol": C664, "side": "sell", "filled_qty": "1",
                "filled_avg_price": "0.1", "status": "filled"}]}
    x.state["orders"]["own"] = own
    x.state["activities"] += [_fill("o1", C663, "own-s", "buy", DEC2),
                              _fill("o2", C664, "own-l", "sell", DEC2)]
    _positions(x, 2, 2)
    d = sess["data"]
    sess["realized_pnl"] = await store.close_leg_trades(
        d["trade_ids"], {"sell": 0.3, "buy": 0.1}, AT_1400, remaining={"sell": 2, "buy": 2},
        originals=d.setdefault("leg_quantity", {}))
    d.update(open_qty=2, closes=[{"stage": "final", "order_ids": ["own"], "filled": 1}])
    await store.save(sess)


async def _statuses():
    return {t.symbol: t.status for t in await _trades()}


BOTH_CLOSED, BOTH_OPEN = ({C663: "closed", C664: "closed"}, {C663: "open", C664: "open"})


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["nothing", "alpaca", "own"])
async def test_half_a_spread_is_never_booked_whatever_was_booked_before(x, monkeypatch, before):
    """The kill buys back the short's rest at an unknown price, the long expires. A leg
    partly booked earlier already has a P&L, so the missing exit price is what tells."""
    if before == "alpaca":
        _clock(monkeypatch, AT_1550)
        await _booked_sweep(x)
        x.state["activities"] += [_fill("l1", C663, "liq-0", "buy", DEC2),
                                  _fill("l2", C664, "liq-1", "sell", DEC2)]
    elif before == "own":
        await _booked_own_close(x)
    else:
        await _spread(x, qty=2)
    booked = (await store.get_session(KEY, DEC2))["realized_pnl"]
    x.fill = {C664: 0}
    await _kill()
    assert await _statuses() == {C663: "closed", C664: "open"}
    x.state["orders"]["k2"]["status"] = "canceled"
    _clock(monkeypatch, AFTER_DEC2)
    x.state["positions"], x.state["alerts"][:] = [], []
    x.state["activities"] += [{**_fill("f1", C663, "k1", "buy", DEC2), "qty": "2"},
                              _nta("OPEXP", C664, -2, "exp", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] is None
    # Booked before, plus the long's 2 expired contracts (bought at 0.40).
    assert row["data"]["pnl_unknown"]["known"] == (booked or 0.0) - 80.0
    assert await _statuses() == BOTH_CLOSED and await ledger.app_net_positions() == {}
    assert len([m for _, m in x.state["alerts"] if "no exit price" in m]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [True, False], ids=["sweep-booked", "sweep-unbooked"])
async def test_alpaca_takes_one_spread_and_the_kill_the_other_two(x, monkeypatch, booked):
    _clock(monkeypatch, AT_1550)
    if booked:
        await _booked_sweep(x)
    else:
        await _spread(x, qty=3)
        _liquidate(x, (C663, "buy", 0.30), (C664, "sell", 0.10))
        _positions(x, 2, 2)
    out = await _kill()
    assert x.sent == [(C663, "buy", 2), (C664, "sell", 2)] and out["fully_flat"] is True
    assert out["trades_closed"] == 2 and await _statuses() == BOTH_CLOSED
    await asyncio.gather(*list(kf._bg))
    assert any("price unknown" in m for _, m in x.state["alerts"])       # never silent
    x.state["positions"] = []
    assert await _restart(monkeypatch) is True


@pytest.mark.asyncio
async def test_alpaca_takes_the_shorts_rest_and_the_kill_the_longs(x, monkeypatch):
    _clock(monkeypatch, AT_1550)
    await _booked_sweep(x)
    _sweep(x, "liq2", [(C663, "buy", 2, 0.35)], "2026-12-02T20:47:06Z")
    _positions(x, 0, 2)
    out = await _kill()
    assert x.sent == [(C664, "sell", 2)] and out["fully_flat"] is True
    assert out["trades_closed"] == 2 and await _statuses() == BOTH_CLOSED


@pytest.mark.asyncio
async def test_a_day_alpaca_closed_entirely_keeps_its_records_for_the_real_price(x, monkeypatch):
    _clock(monkeypatch, AT_1550)
    await _booked_sweep(x)
    _sweep(x, "liq2", [(C663, "buy", 2, 0.35), (C664, "sell", 2, 0.12)], "2026-12-02T20:47:06Z")
    _positions(x, 0, 0)
    out = await _kill()
    await kf.second_pass(0)
    assert x.sent == [] and out["trades_closed"] == 0 and await _statuses() == BOTH_OPEN


@pytest.mark.asyncio
@pytest.mark.parametrize("filled", [0, 1, 2])
async def test_what_the_kill_did_not_close_stays_open_after_a_sweep(x, monkeypatch, filled):
    _clock(monkeypatch, AT_1550)
    await _booked_sweep(x)
    x.fill = {C663: filled, C664: 0}
    await _kill()
    await kf.second_pass(0)
    assert await _statuses() == {C663: "closed" if filled == 2 else "open", C664: "open"}


@pytest.mark.asyncio
async def test_a_killed_day_is_still_rechecked_after_the_strategy_starts_again(x, monkeypatch):
    """Started the next morning: the worker owns today; the killed day is still closed
    when its fill shows up. The same day it stays the worker's."""
    from app.db import base
    from app.db.models import StrategyState
    from app.engine.kill_records import close_flat_records
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    await _kill()
    async with base.session_scope() as db:
        (await db.get(StrategyState, KEY)).status = "scanning"
    x.land("k1", 1)
    x.land("k2", 1)
    assert len(await close_flat_records()) == 0
    _clock(monkeypatch, AFTER_DEC2)
    assert len(await close_flat_records()) == 2 and await _statuses() == BOTH_CLOSED


# --- assigned shares after a kill (CODE REVIEWER: tracked, alerted, covered by a later kill)
@pytest.mark.asyncio
@pytest.mark.parametrize("bell_rings_during_the_kill", [True, False])
async def test_assigned_shares_after_a_kill_are_tracked_and_covered(
        x, monkeypatch, bell_rings_during_the_kill):
    """The kill sold the long but its buy-back of the short never filled; the short is
    assigned: -100 QQQ. The shares are booked as delivered whatever the P&L, and the next
    kill buys them back; then the day settles with its P&L unknown."""
    from app.engine import kill_share_close
    from app.routers import dashboard
    from tests.test_qqq_expiry import _stock
    await _spread(x)
    x.fill = {C663: 0}
    if bell_rings_during_the_kill:
        _clock(monkeypatch, datetime(2026, 12, 2, 20, 59, 30, tzinfo=timezone.utc))
        real = dashboard.close_open_trades

        async def late(*a, **kw):
            _clock(monkeypatch, datetime(2026, 12, 2, 21, 0, 30, tzinfo=timezone.utc))
            return await real(*a, **kw)
        monkeypatch.setattr(dashboard, "close_open_trades", late)
    await _kill()
    assert await _statuses() == {C663: "open", C664: "closed"}
    x.state["orders"]["k1"]["status"] = "canceled"          # the DAY order ends at the bell
    _clock(monkeypatch, AFTER_DEC2)
    x.state["positions"] = [{"symbol": "QQQ", "qty": "-100", "side": "short",
                             "avg_entry_price": "663", "asset_class": "us_equity"}]
    x.state["activities"] += [_fill("f-k2", C664, "k2", "sell", DEC2),
                              _nta("OPASN", C663, 1, "asn", DEC2),
                              _stock(-100, 663, "asn", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "shares_open" and row["data"]["expiry"]["shares"] == -100
    assert await ledger.app_net_positions() == {"QQQ": -100}
    assert [b["quantity"] for b in await expiry.delivered_shares()] == [-100]
    assert any("Delivered -100 QQQ" in m for _, m in x.state["alerts"])

    sent = len(x.sent)
    later = AFTER_DEC2 + timedelta(minutes=10)
    _clock(monkeypatch, later)
    monkeypatch.setattr(kill_share_close, "_now", lambda: later)
    await _kill()
    assert x.sent[sent:] == [("QQQ", "buy", 100)]
    await expiry.reconcile_pending_qqq_expiries(now=later + timedelta(minutes=5))
    row = await store.get_session(KEY, DEC2)
    assert row["status"] == "settled" and row["realized_pnl"] is None
    assert "P&L is unknown" in row["reason"] and await ledger.app_net_positions() == {}
