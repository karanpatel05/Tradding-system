"""Each Alpaca liquidation sweep is priced at its own fill, backed out of the running
totals: from the unrounded notionals when known (sweeps.sweep_price), and in the
expiry reconciler for a short-only remainder after a sweep the runner booked."""
from datetime import datetime, timezone

import pytest

from app.strategies.qqq_credit_spread import expiry, store
from app.strategies.qqq_credit_spread.sweeps import sweep_price
from tests.test_qqq_expiry import AFTER_DEC1, DEC1, KEY, P660, P661, _nta, _pin_ledger_clock
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_short_only_liquidation import _broker_close, _fill, _sized

# 50 lots at 0.1233, then 1 lot at 0.50: running average 6.665 / 51 = 0.130686..,
# which the ledger rounds to 0.1307.
PRIOR = {"qty": 50, "short_qty": 50, "short_price": 0.1233, "short_notional": 6.165}
NOW = {"qty": 51, "price": 0.1307, "notional": 6.665}


def test_notional_back_out_is_exact():
    assert sweep_price(NOW, PRIOR, "short") == 0.5


def test_the_rounded_average_alone_is_off_on_a_small_sweep():
    """Without notionals the 4-dp average's rounding lands whole on the 1-lot sweep."""
    legacy = {k: v for k, v in PRIOR.items() if k != "short_notional"}
    assert sweep_price(NOW, legacy, "short") == 0.5007
    assert sweep_price({"qty": 51, "price": 0.1307}, PRIOR, "short") == 0.5007


@pytest.mark.parametrize("prior", [None, {}, {"qty": 0}])
def test_a_first_sweep_is_priced_at_its_average(prior):
    assert sweep_price(NOW, prior, "short") == 0.1307


def test_rows_booked_before_per_leg_totals_fall_back_to_the_booked_qty():
    assert sweep_price({"qty": -3, "price": 0.10}, {"qty": 1, "long_price": 0.06}, "long") == 0.12


def test_no_new_contracts_means_the_running_average():
    assert sweep_price({"qty": 50, "price": 0.1233}, PRIOR, "short") == 0.1233


@pytest.mark.asyncio
async def test_expiry_prices_a_short_only_remainder_at_its_own_sweep(broker, monkeypatch):  # noqa: F811
    """3 lots. Alpaca's sweep 1 closes 1 spread at 0.25/0.05 and the runner books it;
    sweep 2 closes only the other 2 shorts at 0.40 (the longs expire worthless).
    Alpaca reports the short as 3 at a 0.35 average; the remainder is booked at 0.40."""
    _pin_ledger_clock(monkeypatch, AFTER_DEC1)
    sess = await _sized(broker, 3)
    broker["orders"]["liq"] = _broker_close("liq", [(P660, "sell", 1, 0.05), (P661, "buy", 1, 0.25)])
    broker["orders"]["liq2"] = _broker_close("liq2", [(P661, "buy", 2, 0.40)])
    broker["activities"] += [_fill("liq-l", P660, "liq-0", "sell", 1),
                             _fill("liq-s", P661, "liq-1", "buy", 1),
                             _fill("liq2-s", P661, "liq2-0", "buy", 2),
                             _nta("OPEXP", P660, -2, "exp-long", DEC1)]
    booked = await store.close_leg_trades(sess["data"]["trade_ids"],
                                          {"sell": 0.25, "buy": 0.05},
                                          datetime(2026, 12, 1, 20, 45, tzinfo=timezone.utc),
                                          remaining={"sell": 2, "buy": 2},
                                          originals=sess["data"].setdefault("leg_quantity", {}))
    sess["realized_pnl"] = booked
    sess["data"].update(open_qty=2, broker_liquidation={
        "qty": 1, "short_price": 0.25, "long_price": 0.05, "short_qty": 1, "long_qty": 1,
        "short_notional": 0.25, "long_notional": 0.05})
    await store.save(sess)

    out = await expiry.reconcile_qqq_expiry(await store.get_session(KEY, DEC1), now=AFTER_DEC1)

    assert out["status"] == "settled"
    assert out["data"]["expiry"]["liquidated"]["short"]["price"] == 0.40   # not 0.35
    # sweep 1: (0.45-0.25) - (0.20-0.05) = 0.05 x 100 = 5; then 2 shorts 0.45 -> 0.40
    # = +10 and 2 longs 0.20 -> 0 = -40.
    assert out["realized_pnl"] == pytest.approx(5.0 + 10.0 - 40.0)
