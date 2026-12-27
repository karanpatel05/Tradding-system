"""Strategies section contract: directory, positions ledger, controls, sizing and
performance sources, using real session stores and stubbed quotes."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.models import StrategyState
from app.engine.manager import engine_manager
from app.services import strategy_positions, strategy_summary
from app.services.strategy_summary import ET
from app.strategies.iron_fly import logic as fly_logic
from app.strategies.iron_fly import store as fly_store
from app.strategies.registry import get_strategy, seed_strategy_state
from tests.test_strategy_live_positions import open_strategies

QQQ = "qqq_credit_spread"
SPY = "xsp_iron_fly"            # the registered fly (the SPY fly was removed, ADR-0013)
XSP = "xsp_iron_fly"            # the live fly
LEDGER = "/api/strategies/live-positions"
DAY = date(2026, 11, 30)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(DAY, time(15, 45), ET))
    monkeypatch.setattr(strategy_summary, "today_et", lambda now=None: DAY)

    async def no_quotes(symbols):
        return {}
    monkeypatch.setattr(strategy_positions, "_marks", no_quotes)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/arch.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    asyncio.run(seed_strategy_state())
    client = TestClient(app)  # No lifespan: engine workers stay stopped.
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


async def open_fly(day=DAY, qty=1):
    """A fully open four-leg iron fly with its four ledger rows."""
    opened = datetime.combine(day, time(14, 45), timezone.utc)
    expiry = day.strftime("%y%m%d")
    legs = []
    for role, right, strike, entry in [("short_call", "C", 660, 2.0), ("short_put", "P", 660, 2.2),
                                       ("long_call", "C", 670, .35), ("long_put", "P", 650, .25)]:
        legs.append({"role": role, "action": "SELL" if role.startswith("short") else "BUY",
                     "symbol": f".XSP{expiry}{right}{strike}",
                     "occ": f"XSP{expiry}{right}{strike * 1000:08d}", "right": right,
                     "strike": strike, "qty": qty, "entry_price": entry,
                     "status": "open", "exit_qty": 0})
    fly = await fly_store.create_session(SPY, day, status="open", ticker="XSP", mode="alpaca_paper",
                                         contracts=qty, expiry=day, legs=legs)
    await fly_store.finalize_entry(fly, SPY, opened)
    return fly


async def set_state(key, **fields):
    async with base.session_scope() as db:
        state = await db.get(StrategyState, key)
        for name, value in fields.items():
            setattr(state, name, value)


def directory(client):
    return client.get("/api/strategies/directory").json()


# --- multi-leg holdings and directory-to-ledger consistency ---------------------
def test_open_four_leg_fly_is_four_legs_in_directory_ledger_and_detail(client):
    asyncio.run(open_fly())
    everything = client.get(LEDGER).json()["strategies"][SPY]
    filtered = client.get(LEDGER, params={"strategy": SPY}).json()
    assert list(filtered["strategies"]) == [SPY]
    assert filtered["strategies"][SPY] == everything          # one source, two views
    assert len(everything["positions"]) == 4
    assert {leg["side"] for leg in everything["positions"]} == {"short", "long"}
    assert all(leg["mark"] is None for leg in everything["positions"])   # no quote yet

    summary = directory(client)["strategies"][SPY]
    assert summary["holdings"]["open_legs"] == 4 and summary["holdings"]["closed_today"] == 0
    assert summary["session"]["phase"] == "in_position"

    detail = client.get(f"/api/strategies/{SPY}").json()
    assert detail["holdings"]["open_legs"] == 4 and len(detail["holdings"]["positions"]) == 4
    assert detail["holdings"]["ledger"] == f"{LEDGER}?strategy={SPY}"
    assert detail["phase"] == detail["session"]["phase"] == "in_position"
    # The legacy field still answers with one trade for existing callers.
    assert isinstance(detail["position"], dict) and detail["position"]["symbol"].startswith("XSP")


def test_directory_counts_match_the_ledger_for_every_strategy(client):
    asyncio.run(open_strategies(DAY))   # partly closed QQQ spread + SPY fly with one stop
    ledger = client.get(LEDGER).json()["strategies"]
    listing = directory(client)
    for key in (QQQ, SPY):
        holdings = listing["strategies"][key]["holdings"]
        assert holdings["open_legs"] == len(ledger[key]["positions"]), key
        assert holdings["closed_today"] == len(ledger[key]["closed_positions"]), key
        assert holdings["realized_pnl"] == ledger[key]["realized_pnl"], key
        filtered = client.get(LEDGER, params={"strategy": key}).json()["strategies"][key]
        assert filtered == ledger[key], key
    assert ledger[SPY]["positions"] and len(ledger[SPY]["positions"]) == 4
    assert listing["totals"]["open_legs"] == sum(len(ledger[k]["positions"]) for k in (QQQ, SPY))
    # The flat list carries the same blocks as the keyed directory.
    flat = {s["key"]: s for s in client.get("/api/strategies").json()["strategies"]}
    assert flat[SPY]["holdings"] == listing["strategies"][SPY]["holdings"]


def test_ledger_filter_rejects_unknown_and_untracked_strategies(client):
    assert client.get(LEDGER, params={"strategy": "nope"}).status_code == 404
    assert client.get(LEDGER, params={"strategy": "strategy_2"}).status_code == 409
    assert directory(client)["strategies"]["strategy_2"]["holdings"] is None


# --- pending settlement ----------------------------------------------------------
def test_pending_settlement_reaches_directory_detail_and_ledger(client, monkeypatch):
    asyncio.run(open_strategies(DAY))

    async def pending():
        fly = await fly_store.get_session(SPY, DAY)
        fly.update(status="expiry_pending", reconciliation={"expiry": {"status": "pending"}})
        await fly_store.save(fly)
    asyncio.run(pending())
    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(DAY, time(18), ET))
    ledger = client.get(LEDGER, params={"strategy": SPY}).json()["strategies"][SPY]
    assert ledger["positions"] == [] and ledger["expiry"]["status"] == "expiry_pending"
    summary = directory(client)["strategies"][SPY]
    assert summary["holdings"] == {"available": True, "open_legs": 0,
                                   "closed_today": len(ledger["closed_positions"]),
                                   "pending_settlement": True,
                                   "realized_pnl": ledger["realized_pnl"]}
    assert summary["session"]["phase"] == "awaiting_settlement"   # paused, awaiting proof
    detail = client.get(f"/api/strategies/{SPY}").json()
    assert detail["holdings"]["pending_settlement"] and detail["holdings"]["expiry"]["status"] == "expiry_pending"
    assert detail["session"]["today"]["status"] == "expiry_pending"


# --- sizing models ---------------------------------------------------------------
@pytest.mark.parametrize("stored", [0.0, 400.0, 1000.0])
def test_qqq_size_is_fund_snapshot_whatever_allocation_is_stored(client, monkeypatch, stored):
    """QQQ sizes from the daily fund snapshot: the legacy stored allocation changes
    nothing, cannot be edited, and is not counted as allocated capital."""
    from app.services import fund_allocation as fa

    async def live():
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    asyncio.run(set_state(QQQ, capital_allocation=stored))
    sizing = directory(client)["strategies"][QQQ]["sizing"]
    assert sizing["method"] == "fund_allocation" and sizing["editable"] is False
    assert sizing["basis"] == "projected" and sizing["amount"] == 20000.0 and sizing["units"] == 20
    assert sizing["unit_label"] == "spread" and sizing["applies_to_allocated_capital"] is False
    assert sizing["budget"] is None
    assert "set_allocation" not in directory(client)["strategies"][QQQ]["controls"]["actions"]
    refused = client.put(f"/api/strategies/{QQQ}/allocation", json={"amount": 2500})
    assert refused.status_code == 409 and "no allocation to set" in refused.json()["detail"]
    detail = client.get(f"/api/strategies/{QQQ}").json()
    assert detail["capital_allocation"] == stored and detail["sizing"]["method"] == "fund_allocation"


def test_fly_sizing_is_read_only_fund_allocation(client, monkeypatch):
    from app.services import fund_allocation as fa

    async def live():
        return 40000.0
    monkeypatch.setattr(fa, "read_equity", live)
    sizing = directory(client)["strategies"][XSP]["sizing"]
    assert sizing["method"] == "fund_allocation" and sizing["editable"] is False
    assert sizing["basis"] == "projected" and sizing["amount"] == 20000.0 and sizing["units"] == 6
    assert sizing["budget"] is None and not sizing["applies_to_allocated_capital"]
    refused = client.put(f"/api/strategies/{XSP}/allocation", json={"amount": 9000})
    assert refused.status_code == 409 and "no allocation to set" in refused.json()["detail"]
    assert "set_allocation" not in directory(client)["strategies"][XSP]["controls"]["actions"]


def test_allocated_capital_sums_only_dollar_budgets_of_running_strategies(client, monkeypatch):
    asyncio.run(set_state(QQQ, capital_allocation=1000.0))
    asyncio.run(set_state(XSP, capital_allocation=5000.0))   # stored, but XSP never reads it
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key in (QQQ, XSP))
    totals = directory(client)["totals"]
    # Both size from the fund snapshot: neither is a dollar budget.
    assert totals["running"] == 2 and totals["allocated_capital"] == 0.0
    assert client.get("/api/strategies").json()["totals"] == totals
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key == XSP)
    assert directory(client)["totals"]["allocated_capital"] == 0.0


# --- controls ----------------------------------------------------------------------
@pytest.mark.usefixtures("armed")
def test_paused_and_managing_exits_stay_distinct(client, monkeypatch):
    strat = get_strategy(XSP)
    monkeypatch.setattr(strat, "activation_block_reason", lambda: None)
    asyncio.run(set_state(XSP, status="stopped"))
    paused = directory(client)["strategies"][XSP]["controls"]
    assert paused["state"] == "paused" and paused["can_start"] and not paused["can_pause"]
    assert paused["actions"] == ["start"] and paused["blocked_reason"] is None

    asyncio.run(set_state(XSP, status="exiting"))
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key == XSP)
    exiting = client.get(f"/api/strategies/{XSP}").json()
    assert exiting["controls"]["state"] == "managing_exits" and exiting["controls"]["label"] == "Managing exits"
    assert not exiting["controls"]["can_start"] and not exiting["controls"]["can_pause"]
    assert exiting["session"]["phase"] == "managing_exits"
    refused = client.post(f"/api/strategies/{XSP}/activate")
    assert refused.status_code == 409
    assert refused.json()["detail"] == exiting["controls"]["blocked_reason"] == "Finishing the existing XSP session"


@pytest.mark.usefixtures("armed")
def test_blocked_and_coming_soon_controls_carry_their_reasons(client, monkeypatch):
    strat = get_strategy(QQQ)
    monkeypatch.setattr(strat, "activation_block_reason", lambda: "Order routing is off")
    listing = directory(client)["strategies"]
    assert listing[QQQ]["controls"]["state"] == "blocked"
    assert listing[QQQ]["controls"]["blocked_reason"] == "Order routing is off"
    assert not listing[QQQ]["controls"]["can_start"]
    assert listing["strategy_2"]["controls"]["state"] == "coming_soon"
    assert listing["strategy_2"]["controls"]["actions"] == [] and listing["strategy_2"]["sizing"] is None
    assert client.post(f"/api/strategies/{QQQ}/activate").json()["detail"] == "Order routing is off"


# --- session schedule ------------------------------------------------------------
def test_scheduled_events_follow_each_runner_and_half_days():
    def times(events):
        return {e["kind"]: datetime.fromisoformat(e["at"]).astimezone(ET).strftime("%H:%M") for e in events}

    # QQQ holds to expiry by default (ADR-0022): no 15:50/15:55 close in the schedule.
    assert times(get_strategy(QQQ).schedule(DAY)) == {"entry": "10:30", "exit": "16:00"}
    spy = get_strategy(SPY).schedule(DAY)
    assert times(spy) == {"entry": "09:45", "exit": "16:00"} and not spy[0]["skipped"]
    half_day = date(2026, 11, 27)
    assert times(get_strategy(QQQ).schedule(half_day))["exit"] == "13:00"
    assert not get_strategy(SPY).schedule(half_day)[0]["skipped"]    # ADR-0018: 195 >= 60
    assert get_strategy(QQQ).schedule(date(2026, 11, 26)) == []       # Thanksgiving


def test_every_exit_item_says_whether_it_holds_to_expiry():
    """Clients read ``hold_to_expiry`` on exit items, never the label (base.schedule)."""
    from dataclasses import replace

    from app.strategies.iron_fly.strategy import XspIronFlyStrategy
    from app.strategies.qqq_credit_spread.params import QqqSpreadParams
    from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
    from app.strategies.registry import list_strategies

    def exits(strat):
        return [e for e in strat.schedule(DAY) if e["kind"] == "exit"]

    for strat in list_strategies():                   # every registered timetable
        for e in exits(strat):
            assert isinstance(e.get("hold_to_expiry"), bool), (strat.key, e)
    # Held to expiry: QQQ by default (ADR-0022) and the XSP fly to its cash settlement.
    assert [e["hold_to_expiry"] for e in exits(get_strategy(QQQ))] == [True]
    assert [e["hold_to_expiry"] for e in exits(get_strategy(SPY))] == [True]
    # Closed by an order: QQQ's flat exit and a fly flattened before settlement.
    qqq_close = QqqCreditSpreadStrategy(params=replace(QqqSpreadParams.from_settings(), hold_to_expiry=False))
    assert [(e["label"], e["hold_to_expiry"]) for e in exits(qqq_close)] == [("Flat exit", False)]
    fly = get_strategy(SPY)
    fly_flatten = XspIronFlyStrategy(replace(fly.params, close_before_settlement=True))
    assert [(e["label"], e["hold_to_expiry"]) for e in exits(fly_flatten)] == [
        ("Flatten before settlement", False)]


# --- performance sources -----------------------------------------------------------
def test_paper_sessions_and_backtests_stay_apart_and_labelled(client):
    async def settled():
        await fly_store.create_session(SPY, date(2026, 11, 24), status="settled",
                                       realized_pnl=120.0, mode="alpaca_paper")
    asyncio.run(settled())
    perf = client.get(f"/api/strategies/{SPY}/performance").json()
    assert perf["paper"]["source"] == "sessions" and perf["paper"]["label"] == "Recorded paper sessions"
    assert perf["paper"]["net_pnl"] == 120.0
    assert perf["backtests"]["source"] == "backtest" and perf["backtests"]["label"] == "Historical backtest"
    assert perf["backtests"]["last_run"] is None and perf["backtests"]["note"]
    assert isinstance(perf["backtests"]["reports"], list)
    assert perf["links"] == {"overview": f"/?strategy={SPY}", "backtests": f"/?backtest={SPY}"}
    assert client.get(f"/api/strategies/{SPY}/performance/paper").json() == perf["paper"]
    assert client.get(f"/api/strategies/{SPY}/performance/backtests").json() == perf["backtests"]
    record = client.get(f"/api/strategies/{SPY}/record").json()     # legacy route unchanged
    assert record["source"] == "sessions" and record["label"] == "Recorded paper sessions"
    assert directory(client)["strategies"][SPY]["links"] == perf["links"]
