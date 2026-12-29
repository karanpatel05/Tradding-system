"""Alpaca's own expiration risk close (origin "broker", broker_reason
"options_expiration") on an in-app QQQ spread, at expiry reconciliation:

* Alpaca closes only the short (its FAQ case: the long is far enough OTM to expire):
  the short is booked at Alpaca's fill, the long by its OPEXP, the session settles;
* Alpaca closed part of both legs (booked by the runner) and the rest expired;
* Alpaca closed both legs and the runner never booked them;
* Alpaca closed part of one leg only: ambiguous, alerted exactly once, across restarts.
"""
from copy import deepcopy
from datetime import date, datetime, timezone

import pytest

from app.broker import ledger
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_expiry import (AFTER_DEC1, DEC1, KEY, P660, P661, _clean_recovery,
                                   _nta, _pin_ledger_clock, _session, _stock, _trades,
                                   broker)  # noqa: F401

LIQ_AT = "2026-12-01T20:45:06.781386726Z"


def _broker_close(oid, legs):
    """Alpaca's own close: [(symbol, side, qty, price)]."""
    return {"id": oid, "client_order_id": f"{oid}-uuid", "order_class": "mleg", "symbol": "",
            "status": "filled", "type": "market", "filled_at": LIQ_AT,
            "origin": "broker", "broker_reason": "options_expiration", "source": None,
            "legs": [{"id": f"{oid}-{i}", "symbol": sym, "side": side, "filled_qty": str(q),
                      "filled_avg_price": str(px), "filled_at": LIQ_AT, "status": "filled",
                      "asset_class": "us_option", "origin": "broker",
                      "broker_reason": "options_expiration"}
                     for i, (sym, side, q, px) in enumerate(legs)]}


def _fill(fid, symbol, order_id, side, qty):
    return {"id": fid, "activity_type": "FILL", "type": "fill", "symbol": symbol,
            "order_id": order_id, "side": side, "qty": str(qty), "date": DEC1.isoformat()}


async def _sized(state, qty):
    """The Dec-1 put spread entered at ``qty`` lots (the shared fixture uses 1)."""
    sess = await _session(state, DEC1, "P", P661, P660, 661.0, 660.0, 0.45, 0.20)
    opened = sess["data"]["entry_order"]["order_ids"][0]
    order = state["orders"][opened]
    order["filled_at"] = "2026-12-01T15:30:29.651Z"       # real filled orders carry it
    for leg in order["legs"]:
        leg["filled_at"] = order["filled_at"]
    if qty == 1:
        return sess
    order["filled_qty"] = str(qty)
    for leg in order["legs"]:
        leg["filled_qty"] = str(qty)
    for a in state["activities"]:
        if a["activity_type"] == "FILL":
            a["qty"] = str(qty)
    from app.db import base
    from app.db.models import TradeRecord
    async with base.session_scope() as db:
        for tid in sess["data"]["trade_ids"].values():
            (await db.get(TradeRecord, tid)).quantity = float(qty)
    sess["data"].update(quantity=qty, entry_quantity=qty, open_qty=qty)
    await store.save(sess)
    return await store.get_session(KEY, DEC1)


@pytest.mark.asyncio
async def test_short_only_liquidation_settles_short_at_alpacas_fill(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    broker["orders"]["liq"] = _broker_close("liq", [(P661, "buy", 1, 0.30)])
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)

    assert out["status"] == "settled"
    assert out["realized_pnl"] == -5.0                    # +15 short (0.45 -> 0.30), -20 long
    assert "short closed by Alpaca's expiration liquidation @ 0.30" in out["reason"]
    proof = out["data"]["expiry"]
    assert set(proof["legs"]) == {"long"}                 # the ledger retires only this one
    assert proof["liquidated"]["short"]["price"] == 0.30
    assert proof["liquidated"]["short"]["order_ids"] == ["liq"]
    short, long = await _trades()
    assert (short.status, short.exit_price, short.pnl) == ("closed", 0.30, 15.0)
    assert (long.status, long.exit_price, long.pnl) == ("closed", 0.0, -20.0)
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC1)
    assert net == {} and issues == [] and discrepancies == []
    assert broker["alerts"] == [] and broker["writes"] == []


@pytest.mark.asyncio
async def test_partial_liquidation_booked_by_the_runner_then_the_rest_expires(broker, monkeypatch):
    """3 lots; Alpaca closed 1 spread at 15:45 (the runner booked it: records now 2);
    the other 2 expire worthless."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 3)
    broker["orders"]["liq"] = _broker_close("liq", [(P660, "sell", 1, 0.05), (P661, "buy", 1, 0.25)])
    broker["activities"] += [_fill("liq-l", P660, "liq-0", "sell", 1),
                             _fill("liq-s", P661, "liq-1", "buy", 1),
                             _nta("OPEXP", P661, 2, "exp-short", DEC1),
                             _nta("OPEXP", P660, -2, "exp-long", DEC1)]
    booked = await store.close_leg_trades(sess["data"]["trade_ids"],
                                          {"sell": 0.25, "buy": 0.05},
                                          datetime(2026, 12, 1, 20, 45, tzinfo=timezone.utc),
                                          remaining={"sell": 2, "buy": 2},
                                          originals=sess["data"].setdefault("leg_quantity", {}))
    assert booked == 5.0                                  # (0.45-0.25 - (0.20-0.05)) * 100
    sess["realized_pnl"] = booked
    sess["data"].update(open_qty=2, broker_liquidation={"qty": 1, "short_price": 0.25,
                                                        "long_price": 0.05})
    await store.save(sess)
    sess = await store.get_session(KEY, DEC1)

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)

    assert out["status"] == "settled"
    assert out["realized_pnl"] == 5.0 + 50.0              # + 2 lots of the 0.25 credit
    assert out["data"]["expiry"]["liquidated"] == {}
    short, long = await _trades()
    # The closed rows hold all 3 lots again, at the exit blended across the runner's
    # 1-lot booking and the 2 lots that expired, so qty x (entry - exit) matches the P&L.
    assert (short.status, short.quantity, long.status, long.quantity) == ("closed", 3, "closed", 3)
    for tr, sign in ((short, 1), (long, -1)):
        assert tr.pnl == pytest.approx(sign * (tr.entry_price - tr.exit_price) * 300, abs=0.02)
    assert short.pnl + long.pnl == pytest.approx(55.0)
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC1)
    assert net == {} and issues == [] and discrepancies == []
    assert broker["alerts"] == []


@pytest.mark.asyncio
async def test_both_legs_liquidated_and_never_booked(broker, monkeypatch):
    """The runner was down: Alpaca's close is the whole exit, no expiry evidence needed."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    broker["orders"]["liq"] = _broker_close("liq", [(P660, "sell", 1, 0.06), (P661, "buy", 1, 0.14)])
    broker["activities"] += [_fill("liq-l", P660, "liq-0", "sell", 1),
                             _fill("liq-s", P661, "liq-1", "buy", 1)]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)

    assert out["status"] == "settled"
    assert out["realized_pnl"] == 17.0                    # 0.25 credit - 0.08 debit
    assert out["reason"].startswith("Closed by Alpaca's expiration liquidation")
    assert out["data"]["expiry"]["legs"] == {}
    assert set(out["data"]["expiry"]["liquidated"]) == {"short", "long"}
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC1)
    assert net == {} and issues == [] and discrepancies == []


@pytest.mark.asyncio
async def test_partial_close_of_one_leg_alerts_exactly_once_across_restarts(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 3)
    broker["orders"]["liq"] = _broker_close("liq", [(P661, "buy", 1, 0.30)])
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             _nta("OPEXP", P661, 2, "exp-short", DEC1),
                             _nta("OPEXP", P660, -3, "exp-long", DEC1)]

    for _ in range(2):
        await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
        await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)
    expiry._alerted.clear()                               # a restart forgets the memory
    await expiry.reconcile_pending_qqq_expiries(now=AFTER_DEC1)

    after = await store.get_session(KEY, DEC1)
    assert after["status"] == "error" and after["realized_pnl"] is None
    assert [t.status for t in await _trades()] == ["open", "open"]
    assert len(broker["alerts"]) == 1
    assert "took 1 of 3 short contracts" in broker["alerts"][0][1]
    assert after["data"]["expiry_alerts"] == [
        "Alpaca's expiration close took 1 of 3 short contracts; book the rest by hand"]


@pytest.mark.asyncio
async def test_broker_close_without_a_price_is_ambiguous(broker, monkeypatch):
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    close = _broker_close("liq", [(P661, "buy", 1, 0.30)])
    close["legs"][0]["filled_avg_price"] = None
    broker["orders"]["liq"] = close
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    assert out["status"] == "error"
    assert [t.status for t in await _trades()] == ["open", "open"]
    assert len(broker["alerts"]) == 1 and "usable price" in broker["alerts"][0][1]


@pytest.mark.asyncio
async def test_an_untagged_non_broker_fill_is_still_ambiguous(broker, monkeypatch):
    """A manual (origin client) close on the leg is not Alpaca's expiration close."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    manual = _broker_close("manual", [(P661, "buy", 1, 0.30)])
    manual.update(origin="client", broker_reason=None)
    broker["orders"]["manual"] = manual
    broker["activities"] += [_fill("m-fill", P661, "manual-0", "buy", 1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    # Part H: named for what it is, still never booked by itself.
    assert out["status"] == "error" and out["realized_pnl"] is None
    (_, said, *_), = broker["alerts"]
    assert "closed at Alpaca, not booked yet (closed so far: short 1 of 1, long 0 of 1)" in said
    assert "short 0 / long 1 contracts were still held" in said


@pytest.mark.parametrize("names", ["leg", "parent"])
@pytest.mark.asyncio
async def test_partial_liquidation_fill_may_name_the_leg_or_the_parent(broker, monkeypatch, names):
    """Alpaca's FILL activity names the leg's own order id (seen on 2026-12-03); the
    parent id is accepted too."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 3)
    broker["orders"]["liq"] = _broker_close("liq", [(P660, "sell", 1, 0.05), (P661, "buy", 1, 0.25)])
    ref = (lambda i: f"liq-{i}") if names == "leg" else (lambda i: "liq")
    broker["activities"] += [_fill("liq-l", P660, ref(0), "sell", 1),
                             _fill("liq-s", P661, ref(1), "buy", 1),
                             _nta("OPEXP", P661, 2, "exp-short", DEC1),
                             _nta("OPEXP", P660, -2, "exp-long", DEC1)]
    await store.close_leg_trades(sess["data"]["trade_ids"], {"sell": 0.25, "buy": 0.05},
                                 datetime(2026, 12, 1, 20, 45, tzinfo=timezone.utc),
                                 remaining={"sell": 2, "buy": 2})
    sess["data"].update(open_qty=2, broker_liquidation={"qty": 1})
    await store.save(sess)
    out = await expiry.reconcile_qqq_expiry(await store.get_session(KEY, DEC1), now=AFTER_DEC1)
    assert out["status"] == "settled" and broker["alerts"] == []


@pytest.mark.asyncio
async def test_short_liquidated_and_long_exercised_keeps_the_shares(broker, monkeypatch):
    """Pin: Alpaca closes the short; the long put is exercised (sells 100 QQQ)."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 1)
    broker["orders"]["liq"] = _broker_close("liq", [(P661, "buy", 1, 0.90)])
    broker["activities"] += [_fill("liq-fill", P661, "liq-0", "buy", 1),
                             _nta("OPEXC", P660, -1, "exc", DEC1), _stock(-100, 660, "exc", DEC1)]
    broker["positions"] = [{"symbol": "QQQ", "qty": "100", "side": "short",
                            "avg_entry_price": "660", "asset_class": "us_equity"}]

    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)

    assert out["status"] == "shares_open" and out["realized_pnl"] is None
    proof = out["data"]["expiry"]
    assert set(proof["legs"]) == {"long"} and proof["shares"] == -100
    assert proof["liquidated"]["short"]["price"] == 0.90
    short, long, shares = await _trades()
    assert (short.status, short.exit_price, short.pnl) == ("closed", 0.90, -45.0)
    assert (long.status, long.exit_price) == ("closed", 0.0)
    assert (shares.symbol, shares.side, shares.quantity, shares.entry_price) == ("QQQ", "sell", 100, 660.0)
    assert await ledger.app_net_positions() == {"QQQ": -100}
    net, issues, discrepancies = await _clean_recovery(AFTER_DEC1)
    assert issues == [] and discrepancies == []
