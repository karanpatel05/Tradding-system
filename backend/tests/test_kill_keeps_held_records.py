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
            "side": json["side"], "order_class": "simple", "asset_class": "us_option",
            "qty": str(qty), "legs": None, "submitted_at": "2026-12-02T19:00:00Z"}
        self.land(oid, min(qty, self.fill.get(json["symbol"], qty)))
        return {"id": oid, "status": "accepted"}

    def land(self, oid, filled):
        o = self.state["orders"][oid]
        o.update(filled_qty=str(filled), filled_avg_price="0.5" if filled else None,
                 status="filled" if filled == int(o["qty"]) else
                 "partially_filled" if filled else "new")


@pytest_asyncio.fixture
async def x(broker, monkeypatch):  # noqa: F811
    ex = Exchange(broker, ac.request)
    monkeypatch.setattr(ac, "request", ex.request)
    monkeypatch.setattr(ledger, "request", ex.request)
    monkeypatch.setattr("app.broker.orders._CANCEL_WAIT", 0)
    _clock(monkeypatch, AT_1400)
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
            (await db.get(TradeRecord, tid)).quantity = float(qty)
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
    assert await close_flat_records() == (2 if status == "stopped" else 0)


@pytest.mark.asyncio
async def test_the_recheck_leaves_a_running_worker_alone(x):
    from app.engine.kill_records import close_flat_records
    from app.engine.manager import engine_manager
    await _flat_behind_the_records(x, "stopped")
    task = asyncio.ensure_future(asyncio.sleep(60))
    engine_manager._tasks[KEY] = task
    try:
        assert await close_flat_records() == 0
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
    assert await close_flat_records() == 0


@pytest.mark.asyncio
async def test_the_recheck_keeps_everything_when_alpaca_cant_be_read(x):
    from app.engine.kill_records import close_flat_records
    await _flat_behind_the_records(x, "stopped")
    x.mode = "down"
    assert await close_flat_records() == 0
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
    assert await close_flat_records() == 0
    assert await _records() == {C663: OPEN, C664: OPEN}
    x.state["orders"].clear()
    x.state["orders"].update(full)
    ledger._history.clear()
    assert await close_flat_records() == 2


@pytest.mark.asyncio
async def test_a_late_close_is_alerted_once_with_an_unknown_price(x):
    from app.engine.kill_records import close_flat_records
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    await _kill()
    x.land("k1", 1)
    x.land("k2", 1)
    x.state["alerts"].clear()
    assert await close_flat_records() == 2
    assert await close_flat_records() == 0
    await asyncio.gather(*list(kf._bg))
    msgs = [m for _, m in x.state["alerts"]]
    assert len(msgs) == 1 and "Exit price unknown" in msgs[0]
    assert C663 in msgs[0] and C664 in msgs[0]


# --- the expiry booking after a partial kill --------------------------------------------
@pytest.mark.asyncio
async def test_a_leg_the_kill_closed_unpriced_is_never_booked_as_half_a_spread(x, monkeypatch):
    """The short was bought back by the kill (no known price on its record), the long
    expired: booking the long alone would show a wrong day, so it alerts instead."""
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
    assert row["status"] == "open" and row["realized_pnl"] is None
    assert any("no exit price" in m for _, m in x.state["alerts"])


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
    assert x.state["alerts"]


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
