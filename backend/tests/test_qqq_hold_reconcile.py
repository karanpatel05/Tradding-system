"""ADR-0022 H6, not circular (CODE REVIEWER on #161): the OTM provisional figure the
runner books comes back from the reconciler settled with an adjustment of 0."""
import pytest

from app.strategies.qqq_credit_spread import expiry, store as qstore
from tests.test_qqq_expiry import (AFTER_DEC1, DEC1, P660, P661, _nta, _pin_ledger_clock, dec1)
from tests.test_qqq_expiry import broker  # noqa: F401  (the fixture)
from tests.test_qqq_spread_runner import store


@pytest.mark.asyncio
@pytest.mark.parametrize("fee", [0.0, 0.04])
async def test_otm_provisional_confirms_with_zero_adjustment(broker, monkeypatch, fee):  # noqa: F811
    monkeypatch.setattr(expiry, "FEE_PER_CONTRACT", fee)
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    d = sess["data"]
    fig = await qstore.provisional_expiry(d["trade_ids"], d.get("leg_quantity"), 1.0, fee, "otm")
    sess["status"] = "expiry_pending"
    sess["data"]["provisional_pnl"] = {"pnl": fig, "base": None, "status": "provisional",
                                       "reason": qstore.PROVISIONAL_REASONS["otm"]}
    sess["realized_pnl"] = fig
    await store.save(sess)
    sess = await store.get_session(sess["strategy_key"], DEC1)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    assert out["status"] == "settled"
    assert out["data"]["provisional_pnl"]["adjustment"] == 0.0
    assert out["realized_pnl"] == pytest.approx(fig)


@pytest.mark.asyncio
async def test_a_partly_liquidated_day_settles_with_the_liquidated_count(broker, monkeypatch):  # noqa: F811
    """PM: the settled reason keeps "Alpaca liquidated N of M at D; K held to expiry"."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await dec1(broker)
    sess["status"] = "expiry_pending"
    sess["data"]["broker_liquidation"] = {"qty": 2, "debit": 0.8}
    sess["data"]["open_qty"] = 1
    await store.save(sess)
    sess = await store.get_session(sess["strategy_key"], DEC1)
    broker["activities"] += [_nta("OPEXP", P661, 1, "exp-short", DEC1),
                             _nta("OPEXP", P660, -1, "exp-long", DEC1)]
    out = await expiry.reconcile_qqq_expiry(sess, now=AFTER_DEC1)
    assert out["status"] == "settled"
    assert out["reason"].startswith("Alpaca liquidated 2 of 3 at 0.80; 1 held to expiry - "
                                    "Broker confirmed expiration")


def test_the_liquidation_note_is_empty_without_a_partial_liquidation():
    assert qstore.liquidation_note({}) == ""
    assert qstore.liquidation_note({"broker_liquidation": {"qty": 3, "debit": 0.5},
                                    "open_qty": 0}) == ""        # all liquidated: nothing held
    assert qstore.liquidation_note({"broker_liquidation": {"qty": 61, "debit": 0.8},
                                    "open_qty": 3}) == "Alpaca liquidated 61 of 64 at 0.80; 3 "
    assert qstore.liquidation_note({"broker_liquidation": {"qty": 61}, "open_qty": 3}) == \
        "Alpaca liquidated 61 of 64; 3 "
