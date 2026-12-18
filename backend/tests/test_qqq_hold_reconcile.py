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
