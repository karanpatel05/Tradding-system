"""Expired in-app QQQ spread legs retire only from confirmed Alpaca paper activities.

Recorded-style fixtures for the two real cases: the 2026-12-01 put spread that expired
worthless (two OPEXP) and the 2026-12-02 call spread finishing in the money (OPASN on
the short, OPEXC on the long, each with its linked QQQ stock trade). No network.
"""
from copy import deepcopy
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.broker import alpaca_client as ac, ledger, orders
from app.config import get_settings
from app.db import base
from app.db.models import TradeRecord
from app.engine import recovery
from app.engine.reconciliation import fetch_snapshot, reconcile
from app.strategies.qqq_credit_spread import expiry, store

KEY = "qqq_credit_spread"
DEC1, DEC2 = date(2026, 12, 1), date(2026, 12, 2)
P661, P660 = "QQQ261201P00661000", "QQQ261201P00660000"
C663, C664 = "QQQ261202C00663000", "QQQ261202C00664000"
# 10:00 ET the morning after each session: the paper NTAs have posted.
AFTER_DEC1 = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
AFTER_DEC2 = datetime(2026, 12, 3, 15, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def broker(tmp_path, monkeypatch):
    # Gross P&L is pinned in these tests; the ADR-0012 fee estimate is in test_qqq_fees.
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", 0.0)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/qqq.db")
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    await base.init_db()
    settings = get_settings()
    monkeypatch.setattr(settings, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(ac, "configured", lambda: True)
    monkeypatch.setattr(orders, "_FLATTEN_WAIT", 0)
    state = {"orders": {}, "activities": [], "positions": [], "writes": [], "alerts": []}

    async def request(method, path, *, params=None, json=None, **kwargs):
        if method != "GET":
            state["writes"].append((method, path, json))
            raise AssertionError(f"unexpected write {method} {path}")
        if path == "/v2/orders":
            return deepcopy(list(state["orders"].values()))
        if path.startswith("/v2/orders/"):
            return deepcopy(state["orders"].get(path.removeprefix("/v2/orders/")))
        if path == "/v2/account/activities":
            return deepcopy(state["activities"])
        if path == "/v2/positions":
            return deepcopy(state["positions"])
        raise AssertionError((method, path))

    async def send_alert(kind, message, data=None):
        state["alerts"].append((kind, message))

    monkeypatch.setattr(ac, "request", request)
    monkeypatch.setattr(ledger, "request", request)
    monkeypatch.setattr("app.services.alerts.send_alert", send_alert)
    expiry._alerted.clear()
    yield state
    expiry._alerted.clear()
    await engine.dispose()


def _mleg(oid, short, long, short_px, long_px, filled=1, *, opening=True, status="filled"):
    s_side, l_side = ("sell", "buy") if opening else ("buy", "sell")
    return {"id": oid, "client_order_id": f"tsys-{KEY}-QQQ-{oid}", "order_class": "mleg",
            "status": status, "filled_qty": str(filled), "symbol": "",
            "legs": [{"id": f"{oid}-s", "symbol": short, "side": s_side, "filled_qty": str(filled),
                      "filled_avg_price": str(short_px), "status": status},
                     {"id": f"{oid}-l", "symbol": long, "side": l_side, "filled_qty": str(filled),
                      "filled_avg_price": str(long_px), "status": status}]}


def _fill(fid, symbol, order_id, side, day):
    return {"id": fid, "activity_type": "FILL", "type": "fill", "symbol": symbol,
            "order_id": order_id, "side": side, "qty": "1", "date": day.isoformat()}


def _nta(kind, symbol, qty, event_id, day):
    return {"id": event_id, "activity_type": kind, "date": day.isoformat(), "symbol": symbol,
            "qty": str(qty), "net_amount": "0", "status": "executed"}


def _stock(qty, strike, event_id, day):
    return {**_nta("OPTRD", "QQQ", qty, event_id, day), "price": str(strike),
            "net_amount": str(-qty * strike)}


async def _session(state, day, right, short, long, short_strike, long_strike, short_px, long_px,
                   *, status="error", reason="position still open after the close"):
    """The day's row as the runner leaves it: entered, final close unfilled, held."""
    opened, close = f"open-{day:%m%d}", f"close-{day:%m%d}"
    state["orders"][opened] = _mleg(opened, short, long, short_px, long_px)
    state["orders"][close] = _mleg(close, short, long, 0, 0, filled=0, opening=False,
                                   status="canceled")
    # Alpaca labels an opening short sale "sell_short" in its FILL activities (the
    # order leg says "sell"); seen on the real 2026-12-01 and 12-02 QQQ entries.
    state["activities"] += [_fill(f"fill-{day:%d}-s", short, f"{opened}-s", "sell_short", day),
                            _fill(f"fill-{day:%d}-l", long, f"{opened}-l", "buy", day)]
    sess = await store.create_session(KEY, day, status="open")
    ids = await store.open_leg_trades(KEY, short, long, 1, short_px, long_px,
                                      datetime.combine(day, datetime.min.time(), timezone.utc))
    credit = round(short_px - long_px, 4)
    sess["data"].update(
        signal={"ticker": "QQQ", "session_date": day.isoformat(), "right": right,
                "short_strike": short_strike, "long_strike": long_strike,
                "short_symbol": short, "long_symbol": long},
        quantity=1, trade_ids=ids, entry_quantity=1, open_qty=1, filled_credit=credit,
        entry_order={"status": "filled", "order_ids": [opened]},
        closes=[{"stage": "final", "status": "working_at_deadline", "order_ids": [close]}],
        final_close={"done": True}, after_close_alerted=True)
    sess["status"], sess["reason"] = status, reason
    await store.save(sess)
    return await store.get_session(KEY, day)


async def dec1(state):
    return await _session(state, DEC1, "P", P661, P660, 661.0, 660.0, 0.45, 0.20)


async def dec2(state):
    return await _session(state, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40)


async def _trades():
    async with base.session_scope() as db:
        return (await db.execute(select(TradeRecord).where(
            TradeRecord.strategy_key == KEY).order_by(TradeRecord.id))).scalars().all()


async def _clean_recovery(now):
    net = await ledger.app_net_positions(now=now)
    snap = await fetch_snapshot()
    local = await recovery.local_open_positions()
    return net, snap["issues"], reconcile(snap["positions"], local).discrepancies


def _pin_ledger_clock(monkeypatch, now):
    monkeypatch.setattr(ledger, "_now", lambda: now.astimezone(ledger._ET))


@pytest.mark.asyncio
async def test_dec1_worthless_put_spread_settles_and_leaves_the_ledger(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    # Production today: the dead legs keep the ledger "held" and recovery fails.
    assert await ledger.app_net_positions() == {P661: -1, P660: 1}
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)

    assert out["status"] == "settled"
    assert out["realized_pnl"] == 25.0                       # 0.25 credit, no fees booked
    assert "Broker confirmed expiration" in out["reason"]
    proof = out["data"]["expiry"]
    assert proof["status"] == "confirmed" and proof["shares"] == 0 and proof["cash"] == 0
    assert proof["fees"] == 0
    assert {r: (leg["symbol"], leg["quantity"], [e["type"] for e in leg["events"]])
            for r, leg in proof["legs"].items()} == {
        "short": (P661, 1, ["OPEXP"]), "long": (P660, 1, ["OPEXP"])}
    short, long = await _trades()
    assert (short.status, short.exit_price, short.pnl) == ("closed", 0.0, 45.0)
    assert (long.status, long.exit_price, long.pnl) == ("closed", 0.0, -20.0)
    # Booked on the expiry day's close, not on the day the evidence was read.
    assert short.exit_time.replace(tzinfo=timezone.utc) == datetime(2026, 12, 1, 21, tzinfo=timezone.utc)
    assert round(short.pnl + long.pnl, 2) == out["realized_pnl"]

    net, issues, discrepancies = await _clean_recovery(AFTER_DEC1)
    assert net == {} and issues == [] and discrepancies == []
    assert await ledger.app_net_positions(include_expired=True) == {P661: -1, P660: 1}
    assert broker["alerts"] == [] and broker["writes"] == []


@pytest.mark.asyncio
async def test_dec2_both_itm_call_spread_nets_zero_shares(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await dec2(broker)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)

    assert out["status"] == "settled"
    assert out["realized_pnl"] == -60.0                     # 0.40 credit - $100 delivery
    proof = out["data"]["expiry"]
    assert proof["shares"] == 0 and proof["cash"] == -100
    assert proof["legs"]["short"]["events"][0]["stock_activity_id"] == "asn"
    short, long = await _trades()
    # Net delivery cash fixes the spread's settlement value at the $1 width; it is
    # carried on the short leg, the long leg at 0, so the legs sum to the session.
    assert (short.status, short.exit_price, short.pnl) == ("closed", 1.0, -20.0)
    assert (long.status, long.exit_price, long.pnl) == ("closed", 0.0, -40.0)
    assert round(short.pnl + long.pnl, 2) == out["realized_pnl"]
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC2)
    assert net == {} and issues == [] and discrepancies == []
    assert broker["alerts"] == []


@pytest.mark.asyncio
async def test_pin_case_keeps_delivered_shares_in_the_ledger_and_alerts_once(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC2)
    sess = await dec2(broker)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXP", C664, -1, "exp", DEC2)]
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "short",
                            "avg_entry_price": "663", "asset_class": "us_equity"}]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)
    await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC2)       # a stale copy: no rebook
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)

    assert out["status"] == "shares_open" and out["realized_pnl"] is None
    assert out["data"]["expiry"]["shares"] == -100
    assert await ledger.app_net_positions() == {"QQQ": -100}
    short, long, shares = await _trades()
    assert (short.status, short.exit_price, long.status, long.exit_price) == ("closed", 0.0, "closed", 0.0)
    assert (shares.symbol, shares.side, shares.quantity, shares.entry_price, shares.status) == (
        "QQQ", "sell", 100, 663.0, "open")
    assert out["data"]["expiry"]["stock_trade_id"] == shares.id
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC2)
    assert issues == [] and discrepancies == []
    assert [m for _, m in broker["alerts"]] == [
        "Delivered -100 QQQ shares from the 2026-12-02 spread. The app doesn't buy them back. "
        "Buy them back at Alpaca; Alpaca may also buy them back itself. The app books that "
        "when it matches exactly. A purchase by hand isn't booked yet. " + expiry.XSP_BUYING_POWER_NOTE]
    assert broker["writes"] == []                                # never auto-sold


@pytest.mark.asyncio
async def test_pending_without_activities_changes_nothing(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)
    after = await store.get_session(KEY, DEC1)
    assert out["status"] == "error"
    assert (after["status"], after["reason"], after["data"], after["realized_pnl"]) == (
        sess["status"], sess["reason"], sess["data"], sess["realized_pnl"])
    assert [t.status for t in await _trades()] == ["open", "open"]
    assert await ledger.app_net_positions() == {P661: -1, P660: 1}
    assert broker["alerts"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["duplicate", "wrong_quantity", "foreign_fill"])
async def test_ambiguous_evidence_changes_nothing_and_alerts_once(broker, monkeypatch, problem):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    if problem == "duplicate":
        broker["activities"].append(_nta("OPEXP", P660, -1, "exp-long-again", DEC1))
    elif problem == "wrong_quantity":
        broker["activities"][-2]["qty"] = "2"
    else:   # an untagged liquidation on the strategy's contract
        broker["activities"].append(_fill("liquidation", P661, "broker-liq", "buy", DEC1))

    for _ in range(2):
        out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
        await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)

    after = await store.get_session(KEY, DEC1)
    assert out["status"] == after["status"] == "error"
    alerts = after["data"].pop("expiry_alerts")             # the one-time alert, persisted
    assert len(alerts) == 1
    assert after["data"] == sess["data"] and after["realized_pnl"] is None
    assert [t.status for t in await _trades()] == ["open", "open"]
    assert await ledger.app_net_positions() == {P661: -1, P660: 1}
    assert len(broker["alerts"]) == 1
    kind, message = broker["alerts"][0]
    assert kind == "qqq_spread" and "2026-12-01" in message


@pytest.mark.asyncio
async def test_reconciling_twice_books_once(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    stale = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)
    first = await store.get_session(KEY, DEC1)
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)
    again = await expiry.reconcile_qqq_expiry(stale, now=AFTER_DEC1)    # stale 'error' copy
    assert first["status"] == again["status"] == "settled"
    assert (await store.get_session(KEY, DEC1))["realized_pnl"] == first["realized_pnl"] == 25.0
    assert [(t.status, t.pnl) for t in await _trades()] == [("closed", 45.0), ("closed", -20.0)]
    assert broker["alerts"] == []


@pytest.mark.asyncio
async def test_record_expiry_compare_and_set_ignores_a_stale_copy(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    stale = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    await expiry.reconcile_qqq_expiry(stale, now=AFTER_DEC1)
    booked = await store.get_session(KEY, DEC1)
    trades_before = [(t.status, t.exit_price, t.pnl, t.exit_time) for t in await _trades()]
    other = deepcopy(stale)
    other.update(status="settled", realized_pnl=999.0, reason="stale")
    other["data"]["expiry"] = {"status": "confirmed", "shares": 0, "legs": {}}
    short_id = stale["data"]["trade_ids"]["sell"]
    row, did_book = await store.record_expiry(
        other, "error", [(short_id, 5.0, -455.0)], datetime(2026, 12, 1, 21, tzinfo=timezone.utc))
    assert did_book is False
    assert row == booked == await store.get_session(KEY, DEC1)
    assert [(t.status, t.exit_price, t.pnl, t.exit_time) for t in await _trades()] == trades_before
    assert len(await _trades()) == 2


@pytest.mark.asyncio
async def test_runner_save_cannot_undo_a_settled_expiry(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    stale = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    await expiry.reconcile_qqq_expiry(stale, now=AFTER_DEC1)
    await store.save(stale)                       # an older in-memory runner copy
    assert (await store.get_session(KEY, DEC1))["data"]["expiry"]["status"] == "confirmed"
    assert await ledger.app_net_positions() == {}


@pytest.mark.asyncio
async def test_same_day_holding_session_is_left_to_the_runner(broker, monkeypatch):
    evening = datetime(2026, 12, 2, 21, 30, tzinfo=timezone.utc)
    _pin_ledger_clock(monkeypatch, evening)
    await _session(broker, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                   status="closing", reason="")
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]
    await expiry.reconcile_pending_qqq_expiries(now=evening)
    assert (await store.get_session(KEY, DEC2))["status"] == "closing"
    # The next morning the day is past and the runner no longer writes it.
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC2)
    assert (await store.get_session(KEY, DEC2))["status"] == "settled"


@pytest.mark.asyncio
async def test_confirmed_evidence_that_disagrees_with_tagged_fills_fails_closed(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    assert (await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1))["status"] == "settled"
    for leg in broker["orders"]["open-1201"]["legs"]:
        leg["filled_qty"] = "0"
    with pytest.raises(ledger.LedgerIncomplete):
        await ledger.app_net_positions()


@pytest.mark.usefixtures("armed")
@pytest.mark.asyncio
async def test_kill_switch_sees_nothing_to_close_after_confirmed_expiry(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    assert "No open positions" in await orders.flatten_all()
    assert broker["writes"] == []


@pytest.mark.asyncio
async def test_startup_recovery_books_confirmed_expiry_before_comparing(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    monkeypatch.setattr(recovery, "_schedule_backfill", lambda: None)
    await dec1(broker)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    assert await recovery.run_recovery()
    assert (await store.get_session(KEY, DEC1))["status"] == "settled"
    assert broker["alerts"] == []
