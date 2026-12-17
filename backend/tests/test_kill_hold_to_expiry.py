"""The kill switch on a QQQ hold-to-expiry day (ADR-0022; the PM's three kill gaps).

1. Between the 16:00 close and the runner's 16:04 pass the day's row is still "open". A
   kill then must send nothing for contracts past their last session (they can't trade),
   and must not fail on them: whether Alpaca still lists them or already dropped them.
   After the expiry window (09:30 ET next session day) an unbooked leg fails closed again.
2. The ledger close after a kill must leave those legs' TradeRecords open, so the morning
   expiry reconciler can still book the day.
"""
from datetime import datetime, timezone

import pytest

from app.broker import orders
from app.engine.worker import close_open_trades
from app.strategies.qqq_credit_spread import expiry, store
from tests.test_qqq_awaiting_expiry import PAST_0930, _at
from tests.test_qqq_expiry import (AFTER_DEC2, C663, C664, DEC2, KEY, _nta, _session, _stock,
                                   _trades)
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

AT_1602 = datetime(2026, 12, 2, 21, 2, tzinfo=timezone.utc)      # 16:02 ET on 12-02
LISTED = [{"symbol": C663, "qty": "-1", "side": "short", "asset_class": "us_option"},
          {"symbol": C664, "qty": "1", "side": "long", "asset_class": "us_option"}]


async def open_at_the_close(state):
    """The runner's row before its 16:04 pass: still "open", legs held to expiry."""
    return await _session(state, DEC2, "C", C663, C664, 663.0, 664.0, 0.80, 0.40,
                          status="open", reason=None)


@pytest.mark.asyncio
async def test_kill_after_the_bell_sends_nothing_while_alpaca_still_lists_the_legs(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    msg = await orders.flatten_all()                     # no "Flatten incomplete"
    assert broker["writes"] == []                        # no market close after the bell
    assert f"{orders.PAST_CLOSE}: {C663} x1, {C664} x1 (past the close, nothing sent)" in msg
    assert msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_kill_after_the_bell_defers_when_alpaca_already_dropped_the_legs(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = []                             # not "account position differs: 0"
    msg = await orders.flatten_all()
    assert broker["writes"] == []
    assert "awaiting broker expiry booking" in msg and msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_routing_off_kill_after_the_bell_reports_the_held_legs(broker, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)
    _at(monkeypatch, AT_1602)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    msg = await orders.flatten_all()
    assert orders.PAST_CLOSE in msg and msg.endswith("No open positions.")


@pytest.mark.asyncio
async def test_an_unbooked_leg_after_the_expiry_window_still_fails_closed(
        broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, PAST_0930)
    await open_at_the_close(broker)
    broker["positions"] = list(LISTED)
    with pytest.raises(RuntimeError, match="Flatten incomplete") as err:
        await orders.flatten_all()
    assert "past the close, not booked by the broker's expiry activities; nothing sent" in str(err.value)
    assert broker["writes"] == []                        # still never traded


@pytest.mark.asyncio
async def test_kill_leaves_the_legs_open_for_the_morning_expiry_booking(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, AT_1602)
    sess = await open_at_the_close(broker)
    await close_open_trades()                            # the kill's ledger close at 16:02
    assert [(t.symbol, t.status, t.pnl) for t in await _trades()] == [
        (C663, "open", None), (C664, "open", None)]

    # The next morning the broker's activities post and the reconciler books the day.
    _at(monkeypatch, AFTER_DEC2)
    broker["activities"] += [_nta("OPASN", C663, 1, "asn", DEC2), _stock(-100, 663, "asn", DEC2),
                             _nta("OPEXC", C664, -1, "exc", DEC2), _stock(100, 664, "exc", DEC2)]
    out = await expiry.reconcile_qqq_expiry(await store.get_session(KEY, DEC2), now=AFTER_DEC2)
    assert out["status"] == "settled" and out["realized_pnl"] == -60.0
    assert {t.status for t in await _trades()} == {"closed"}
    assert sess["id"] == out["id"]


@pytest.mark.asyncio
async def test_kill_before_the_close_still_closes_the_records(broker, monkeypatch):  # noqa: F811
    _at(monkeypatch, datetime(2026, 12, 2, 20, 58, tzinfo=timezone.utc))   # 15:58 ET
    await open_at_the_close(broker)
    assert await close_open_trades() == 2
    assert {t.status for t in await _trades()} == {"closed"}
