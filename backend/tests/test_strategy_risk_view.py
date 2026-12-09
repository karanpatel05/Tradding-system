"""GET /api/strategies/{key}/risk for strategies with their own risk rules (XSP fly, QQQ
spread): their real halt, loss limit, fund and max loss, never the generic RiskEngine
built from a 0 capital allocation (which showed "halted" on any flat day)."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db
from app.services import fund_allocation as fa
from app.services.strategy_summary import today_et

XSP, QQQ = "xsp_iron_fly", "qqq_credit_spread"


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/risk.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))

    async def setup():
        await init_db()
        from app.strategies.registry import seed_strategy_state
        await seed_strategy_state()
    asyncio.run(setup())

    async def no_equity():
        return None
    monkeypatch.setattr(fa, "read_equity", no_equity)
    fa.reset_equity_cache()
    yield TestClient(app_())
    fa.reset_equity_cache()
    asyncio.run(engine.dispose())


def app_():
    from app.main import app
    return app


def _fly(legs=None, **fields):
    from app.strategies.iron_fly import store

    async def go():
        nonlocal legs
        legs = legs or [{"role": r, "qty": 2, "exit_qty": x, "symbol": f".XSP{r}", "action": "SELL"}
                        for r, x in (("short_call", 2), ("short_put", 0), ("long_call", 0),
                                     ("long_put", 0))]
        await store.create_session(XSP, today_et(), status="open", ticker="XSP",
                                   mode="alpaca_paper", legs=legs, **fields)
    asyncio.run(go())


def test_a_flat_day_without_a_session_is_not_halted(client):
    """The bug: equity 0 and halted=True on any flat day. Now the fly's own state."""
    r = client.get(f"/api/strategies/{XSP}/risk").json()
    assert r["source"] == "strategy" and r["halted"] is False and r["halt_reason"] is None
    assert r["realized_today"] == 0.0 and r["max_risk"] is None
    assert r["equity"] is None                       # no fund read (equity unavailable)
    assert r["sizing_equity"] is None and r["sizing_equity_label"] is None
    assert r["used_cash"] is None and r["max_positions"] is None   # generic-only keys
    assert "running" in r and "daily_loss_rule" in r


def test_the_fly_reports_its_real_halt_limit_pnl_and_max_loss(client):
    from app.strategies.iron_fly import store
    _fly(contracts=2, max_loss=900.0, extra_pnl=-120.0, fees=4.88)      # no leg exit priced
    asyncio.run(store.set_halt("max_daily_loss breached", key=XSP))
    r = client.get(f"/api/strategies/{XSP}/risk").json()
    assert r["halted"] is True and r["halt_reason"] == "max_daily_loss breached"
    assert r["daily_loss_limit"] == -2000.0           # $1,000 per fly x 2 flies entered
    assert "per fly x 2" in r["daily_loss_rule"]
    assert r["realized_today"] == pytest.approx(-124.88)
    assert r["max_risk"] == 900.0 and r["open_positions"] == 3     # one leg fully closed
    assert r["session_status"] == "open"


def test_a_losing_fly_day_that_is_not_breached_is_not_halted(client):
    _fly(contracts=1, max_loss=450.0, realized_pnl=-80.0)
    r = client.get(f"/api/strategies/{XSP}/risk").json()
    assert r["halted"] is False and r["realized_today"] == -80.0
    assert r["daily_loss_limit"] == -1000.0


def test_the_fund_snapshot_is_the_equity_shown(client, monkeypatch):
    async def equity():
        return 100000.0
    monkeypatch.setattr(fa, "read_equity", equity)
    fa.reset_equity_cache()
    r = client.get(f"/api/strategies/{XSP}/risk").json()
    pct = asyncio.run(fa.get_percents())[0][XSP]
    assert r["equity"] == round(100000.0 * pct / 100, 2) and r["equity_basis"] == "projected"
    assert r["sizing_equity"] == r["equity"]
    assert r["sizing_equity_label"] == "fund · projected from live equity"
    units = fa.position_for(r["equity"], fa.UNIT_CAPITAL[XSP])
    assert r["daily_loss_limit"] == (-1000.0 * units if units else None)


def test_qqq_reports_no_halt_no_daily_stop_and_its_spread_max_loss(client):
    from app.strategies.qqq_credit_spread import store

    async def go():
        sess = await store.create_session(QQQ, today_et())
        sess["status"] = "open"
        sess["data"] = {"filled_credit": 0.40, "entry_quantity": 52, "open_qty": 52}
        await store.save(sess)
    asyncio.run(go())
    r = client.get(f"/api/strategies/{QQQ}/risk").json()
    assert r["source"] == "strategy" and r["halted"] is False and r["halt_reason"] is None
    assert r["daily_loss_limit"] is None and "capped by the spread" in r["daily_loss_rule"]
    assert r["max_risk"] == pytest.approx(3120.0)    # (1.00 - 0.40) x 100 x 52
    assert r["open_positions"] == 52 and r["realized_today"] == 0.0


def test_a_stopped_leg_counts_in_realized_while_the_fly_is_open(client):
    """CODE REVIEWER R1: a stop books on the leg (exit_qty/exit_price), not extra_pnl."""
    legs = [
        {"role": "short_call", "action": "SELL", "qty": 2, "entry_price": 2.00,
         "exit_qty": 2, "exit_price": 6.50, "symbol": ".XSPc"},           # stopped: -900
        {"role": "short_put", "action": "SELL", "qty": 2, "entry_price": 2.20,
         "exit_qty": 0, "symbol": ".XSPp"},
        {"role": "long_call", "action": "BUY", "qty": 2, "entry_price": 0.35,
         "exit_qty": 1, "exit_price": 0.80, "symbol": ".XSPlc"},           # 1 unwound: +45
        {"role": "long_put", "action": "BUY", "qty": 2, "entry_price": 0.25,
         "exit_qty": 0, "symbol": ".XSPlp"},
    ]
    _fly(legs=legs, contracts=2, max_loss=900.0, extra_pnl=-10.0, fees=12.20)
    r = client.get(f"/api/strategies/{XSP}/risk").json()
    assert r["realized_today"] == pytest.approx(-900.0 + 45.0 - 10.0 - 12.20)
    assert r["open_positions"] == 3 and r["halted"] is False
