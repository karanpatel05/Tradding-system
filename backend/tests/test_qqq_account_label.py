"""QQQ shows the real account: the broker label and the day's account stamp."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.broker import account_mode as am
from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker
from tests.test_qqq_spread_runner import clean_db  # noqa: F401  (autouse: fresh rows)


def test_the_broker_label_follows_the_account_mode(monkeypatch):
    b = AlpacaSpreadBroker("qqq_credit_spread")
    assert "paper" in b.name.lower()
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(am, "mode", lambda: "live")
    assert "live" in b.name.lower() and "paper" not in b.name.lower()


@pytest.mark.asyncio
async def test_the_day_is_stamped_with_its_account(monkeypatch):
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store

    async def fund_fn(d):
        return fs(1, 2000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["data"]["account"] == "paper"


@pytest.mark.asyncio
async def test_an_existing_stamp_is_never_rewritten(monkeypatch):
    """A day keeps the account it ran on, whatever the mode is later."""
    from tests.test_qqq_fund_sizing import DAY, KEY, PLAN, _runner, fs, run_until
    from app.strategies.qqq_credit_spread import store
    await store.create_session(KEY, DAY, data={"account": "paper"})
    monkeypatch.setattr(am, "mode", lambda: "live")

    async def fund_fn(d):
        return fs(1, 2000.0)
    r, clock, broker = _runner(fund_fn)
    await run_until(r, clock, PLAN.entry + timedelta(minutes=11))
    assert (await store.get_session(KEY, DAY))["data"]["account"] == "paper"
