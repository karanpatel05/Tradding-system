"""Range-edge in the strategy list (ADR-0032): the dashboard shows it, nothing can start it,
and today's strategies don't notice it."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from itertools import product
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app import main
from app.broker import account_mode as am
from app.broker import alpaca_client as ac
from app.config import get_settings
from app.db.base import init_db, session_scope
from app.db.models import (FundAllocation, FundSnapshot, OrderIntent, QqqSpreadSession, StrategyState,
                           TradeRecord)
from app.engine import kill_followup
from app.engine.manager import engine_manager
from app.engine.worker import run_strategy
from app.services import fund_allocation as fa
from app.services import strategy_caps
from app.strategies import registry
from app.strategies.qqq_range_edge.strategy import NOT_FINISHED, NotFinished
from tests._subprocess import run_python

XSP, QQQ, EDGE = "xsp_iron_fly", "qqq_credit_spread", "qqq_range_edge"
DAY = date(2026, 12, 21)
STATUSES = ("idle", "scanning", "active", "paused", "exiting", "stopped")
BEFORE = json.loads((Path(__file__).parent / "fixtures" / "caps_shares_sizes.json").read_text())


async def _state(status: str | None) -> None:
    async with session_scope() as db:
        await db.execute(delete(StrategyState).where(StrategyState.key == EDGE))
        if status is not None:
            db.add(StrategyState(key=EDGE, name="old name", ready=True, status=status))


async def _status() -> str | None:
    async with session_scope() as db:
        row = await db.get(StrategyState, EDGE)
        return row.status if row else None


async def _left_behind() -> list[int]:
    """Rows only a trading strategy writes."""
    async with session_scope() as db:
        return [(await db.execute(select(func.count()).select_from(m).where(m.strategy_key == EDGE))).scalar()
                for m in (QqqSpreadSession, TradeRecord, OrderIntent)]


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """No strategy of today is on, and any request to Alpaca or for a price is noted."""
    asyncio.run(init_db())

    async def others_off():
        await registry.seed_strategy_state()
        async with session_scope() as db:
            for row in (await db.execute(select(StrategyState))).scalars():
                row.status = "idle"
            await db.execute(delete(FundAllocation))
            await db.execute(delete(FundSnapshot))
    asyncio.run(others_off())
    asked = []

    async def request(method, path, *a, **kw):
        asked.append((method, path))
        raise ac.AlpacaError(500, "made up")
    monkeypatch.setattr(ac, "request", request)
    from app.marketdata import facade
    for name in ("bars", "option_nbbo", "symbol_nbbo"):
        if hasattr(facade, name):
            async def price(*a, _name=name, **kw):
                asked.append(("price", _name))
                raise OSError("made up")
            monkeypatch.setattr(facade, name, price)
    before = am.db_caps()
    yield asked
    am.set_db_caps(before)
    asyncio.run(others_off())
    asyncio.run(_state(None))


def nothing_happened(asked) -> None:
    assert asked == [] and asyncio.run(_left_behind()) == [0, 0, 0]
    assert not engine_manager.is_running(EDGE)


# --- it can't start -----------------------------------------------------------------------------
# Every address that writes for one strategy: (method, path, body, the answer for range-edge).
WRITES = [("post", "/{key}/activate", None, 409), ("post", "/{key}/stop", None, 200),
          ("put", "/{key}/allocation", {"amount": 5000}, 409),
          ("put", "/{key}/direction", {"direction": "long"}, 200),
          ("put", "/{key}/cap", {"cap": 1, "expected_cap": 0, "confirm_real_money": True}, 404)]


def test_every_address_that_writes_is_in_the_list_above():
    writes = {(m.lower(), r.path.removeprefix("/api/strategies")) for r in main.app.routes
              if getattr(r, "path", "").startswith("/api/strategies/{key}")
              for m in r.methods - {"GET", "HEAD", "OPTIONS"}}
    assert writes == {(m, p) for m, p, *_ in WRITES}


@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("method, path, body, answer", WRITES)
@pytest.mark.parametrize("status", STATUSES)
def test_no_address_starts_it(quiet, status, method, path, body, answer):
    asyncio.run(_state(status))
    r = getattr(TestClient(main.app), method)(
        "/api/strategies" + path.format(key=EDGE), **({"json": body} if body else {}))
    assert r.status_code == answer, r.text
    if path.endswith("activate"):
        assert r.json()["detail"] == NOT_FINISHED
    assert asyncio.run(_status()) in (status, "stopped")
    nothing_happened(quiet)


@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("status", STATUSES)
def test_no_saved_status_starts_it_at_boot(quiet, status):
    asyncio.run(_state(status))

    async def boot():
        await registry.seed_strategy_state()
        await main._resume_active_workers()
        await asyncio.sleep(0.05)
        return engine_manager.running_workers()
    assert asyncio.run(boot()) == []
    assert asyncio.run(_status()) == ("idle" if status in ("scanning", "active", "paused") else status)
    nothing_happened(quiet)


@pytest.mark.usefixtures("armed")
def test_even_a_direct_start_ends_at_once(quiet):
    async def go():
        await engine_manager.start_worker(EDGE, run_strategy(registry.get_strategy(EDGE)))
        await asyncio.sleep(0.05)
        return engine_manager.running_workers()
    assert asyncio.run(go()) == []
    for call in ("run_live", "select_best"):
        with pytest.raises(NotFinished):
            asyncio.run(getattr(registry.get_strategy(EDGE), call)(*([[]] if call == "select_best" else [])))
    nothing_happened(quiet)


def test_nothing_calls_into_it_and_it_never_has_a_way_on():
    edge = registry.get_strategy(EDGE)
    assert (edge.key, edge.ready) == ("qqq_range_edge", True)        # #295 hides its card by this key
    assert not (edge.managed_exit or edge.archived or edge.external_runner)
    for hook in ("end_entry_wait", "after_kill_reconcile", "shutdown", "manage_existing", "held_state"):
        assert not hasattr(edge, hook), hook
    assert edge.activation_block_reason() == edge.resume_block_reason() == NOT_FINISHED
    assert edge.chart_symbols == () and edge.backfill_specs("QQQ") == []
    assert edge not in kill_followup._hooks()


def test_loading_it_loads_nothing_that_trades_or_reads_prices(tmp_path):
    out = run_python("""
import sys
from app.strategies.qqq_range_edge import QqqRangeEdgeStrategy, strategy, rule
print("LOADED", sorted(m for m in sys.modules
                       if m.startswith(("app.broker", "app.tastytrade", "app.marketdata"))))
""", DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/own.db")
    assert "LOADED []" in out.stdout, out.stderr[-1500:]


# --- what the dashboard gets ------------------------------------------------------------------------
def test_the_card_says_why_it_is_off_and_offers_nothing(quiet):
    client = TestClient(main.app)
    listed = {s["key"]: s for s in client.get("/api/strategies").json()["strategies"]}
    quiet.clear()                        # the page asks for the account, for the others' sizes
    detail = client.get(f"/api/strategies/{EDGE}").json()
    for card in (listed[EDGE], detail):
        assert card["controls"]["blocked_reason"] == NOT_FINISHED
        assert (card["controls"]["state"], card["controls"]["can_start"], card["controls"]["actions"]) == (
            "blocked", False, [])
        assert card["sizing"]["units"] == 0 and card["sizing"]["editable"] is False
    # The page decides by these words and values (frontend, #300).
    assert listed[EDGE]["category"].startswith("Options")
    assert listed[EDGE]["sizing"]["method"] != "fund_allocation"
    assert client.get(f"/api/strategies/{EDGE}/backtest/reports").json()["can_run"] is False
    assert listed[EDGE]["execution"] == "Not connected" and "Not trading" in listed[EDGE]["description"]
    assert client.get(f"/api/strategies/{EDGE}/backtest/stream").status_code == 409
    for path in ("record", "performance", "pnl", "position", "positions", "risk", "backtest"):
        assert client.get(f"/api/strategies/{EDGE}/{path}").status_code == 200, path
    nothing_happened(quiet)


# --- today's strategies don't notice it ---------------------------------------------------------------
@pytest.fixture
def without(monkeypatch):
    """The strategy list as it was."""
    def remove():
        monkeypatch.setattr(registry, "_STRATEGIES",
                            {k: s for k, s in registry._STRATEGIES.items() if k != EDGE})
    return remove


def test_it_is_last_in_the_list_and_in_no_list_that_sizes(without):
    after = [s.key for s in registry.list_strategies()]
    assert after[-1] == EDGE and EDGE not in am.CAP_KEYS and EDGE not in fa.UNIT_CAPITAL
    listed = fa.listed_keys()
    without()
    assert [s.key for s in registry.list_strategies()] == after[:-1] and fa.listed_keys() == listed


MAINS_DAY = {"no trade": None, "zero": ("closed", 0.0, {}), "a gain": ("closed", 41.5, {}),
             "provisional": ("expiry_pending", -75.08, {
                 "provisional_pnl": {"pnl": -75.08, "base": None, "status": "provisional", "reason": "made up"},
                 "held_to_expiry": {"expected_pnl": -75.08, "reason": "made up"}}),
             "unreadable": ("closed", 41.5, {})}


@pytest.fixture
def mains_day(request, monkeypatch):
    from app.services import strategy_positions
    today = strategy_positions.positions_as_of().date()
    row = MAINS_DAY[request.param]

    async def save():
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == QQQ, QqqSpreadSession.session_date == today))
            if row is not None:
                db.add(QqqSpreadSession(strategy_key=QQQ, session_date=today, status=row[0],
                                        realized_pnl=row[1], data=row[2]))

    async def clear():
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == QQQ, QqqSpreadSession.session_date == today))
    asyncio.run(save())
    if request.param == "unreadable":
        real = strategy_positions.tracked_holdings

        async def fails(strat, *a, **kw):
            if strat.key == QQQ:
                raise OSError("made up")
            return await real(strat, *a, **kw)
        monkeypatch.setattr(strategy_positions, "tracked_holdings", fails)
    yield request.param
    asyncio.run(clear())


@pytest.mark.parametrize("mains_day", MAINS_DAY, indirect=True)
def test_the_strategies_page_says_the_same_about_the_others(quiet, mains_day, without):
    """Only two things may differ: its own row, and the count of strategies."""
    def answers():
        client = TestClient(main.app)
        quiet.clear()
        fa.reset_equity_cache()
        listed = client.get("/api/strategies").json()
        asked.append(list(quiet))
        live = client.get("/api/strategies/live-positions").json()
        return listed, live["strategies"]
    asked = []
    after, positions = answers()
    without()
    before, positions_before = answers()
    assert asked[0] == asked[1]                      # not one request more to Alpaca
    # the case is the one it says it is, so the comparison isn't between two empty pages
    totals = {"no trade": (0, 0), "zero": (0, 0), "a gain": (41.5, 0), "provisional": (-75.08, 0),
              "unreadable": (None, None)}[mains_day]
    assert (before["totals"]["session_realized_pnl"], before["totals"]["open_legs"]) == totals
    assert (before["totals"].get("session_pnl_status") == "provisional") is (mains_day == "provisional")
    own = after["strategies"].pop()
    assert own["key"] == EDGE and after["totals"].pop("ready") == before["totals"].pop("ready") + 1
    assert after == before
    held = positions.pop(EDGE)
    assert held["positions"] == held["closed_positions"] == []
    assert not [k for k, v in held.items() if v is None]
    assert {held[k] for k in ("realized_pnl", "unrealized_pnl", "fees", "gross_realized",
                              "fees_to_close_est")} == {0}
    assert positions.keys() == positions_before.keys()
    # Zero, not unknown: one unknown figure would blank the totals of all strategies.
    assert (own["session_pnl"], own["month_pnl"], own["year_pnl"]) == (0, 0, 0)
    assert (own["session"]["realized_pnl"], own["holdings"]["open_legs"]) == (0, 0)


CAPS = {"none saved": {}, "0 and 1": {XSP: 0, QQQ: 1}, "4 and 10": {XSP: 4, QQQ: 10},
        "only xsp": {XSP: 2}, "not read": None}
ENV = {"no env": (None, None), "env 2 and 3": (2, 3), "env 0 and 1": (0, 1)}
SHARES = {"none saved": {}, "0 and 100": {XSP: 0.0, QQQ: 100.0}, "60 and 40": {XSP: 60.0, QQQ: 40.0},
          "only qqq": {QQQ: 100.0}}


def test_the_caps_are_what_they_were(monkeypatch):
    s, now = get_settings(), {}
    for mode, (cn, caps), (en, env) in product((True, False), CAPS.items(), ENV.items()):
        monkeypatch.setattr(am, "is_live", lambda mode=mode: mode)
        monkeypatch.setattr(s, "xsp_fly_max_flies", env[0])
        monkeypatch.setattr(s, "qqq_spread_max_spreads", env[1])
        am.set_db_caps(caps)
        now[f"{'live' if mode else 'paper'} | {cn} | {en}"] = [
            am.strategy_cap(XSP), am.strategy_cap(QQQ), am.capped(XSP, 7), am.capped(QQQ, 7)]
    assert now == BEFORE["caps"] and len(now) == 30


@pytest.mark.parametrize("name", SHARES)
def test_the_shares_sizes_and_the_allocation_answer_are_what_they_were(monkeypatch, without, name):
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(get_settings(), "xsp_fly_max_flies", None)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", None)

    async def save():
        async with session_scope() as db:
            for k, v in SHARES[name].items():
                db.add(FundAllocation(strategy_key=k, percent=v))
        percents, saved = await fa.get_percents()
        assert [percents[XSP], percents[QQQ], saved, list(percents)] == BEFORE["shares"][name]
    asyncio.run(save())
    for equity, cn in product((800.0, 12345.67, 54321.0), ("none saved", "0 and 1", "4 and 10")):
        async def read(equity=equity):
            return equity

        async def refresh(cn=cn):
            am.set_db_caps(CAPS[cn])
            return CAPS[cn]
        monkeypatch.setattr(fa, "read_equity", read)
        monkeypatch.setattr(strategy_caps, "refresh", refresh)

        async def sizes():
            async with session_scope() as db:
                await db.execute(delete(FundSnapshot))
            out = [await fa.fund_sizing(k, DAY) for k in (XSP, QQQ)]
            snapshot = (await fa.today_snapshot(DAY))["allocations"]
            return [v for f in out for v in (f.fund, f.position, f.percent)], snapshot
        got, snapshot = asyncio.run(sizes())
        assert got == BEFORE["sizes"][f"{name} | {equity:g} | {cn}"] and set(snapshot) == {XSP, QQQ}

    from app.routers import allocation

    class Fixed(allocation.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 21, 10, 0, tzinfo=tz)
    monkeypatch.setattr(allocation, "datetime", Fixed)

    from app.auth import session as auth
    monkeypatch.setattr(auth, "_SCRYPT_N", 2 ** 14)
    auth.set_password("made up for this test")
    client = TestClient(main.app)                   # live mode answers only after a login
    assert client.post("/api/session/login", json={"password": "made up for this test"},
                       headers={"Origin": "http://testserver"}).status_code == 204

    def answer():
        fa.reset_equity_cache()
        r = client.get("/api/allocation")
        assert r.status_code == 200 and [s["key"] for s in r.json()["strategies"]] == [QQQ, XSP]
        return r.content
    now = answer()
    without()
    assert answer() == now


@pytest.mark.usefixtures("armed")
def test_the_version_before_runs_with_the_row_this_one_saved(quiet, without):
    """After a rollback: the row stays in the database and nobody reads it."""
    asyncio.run(_state("scanning"))
    without()

    async def boot():
        await registry.seed_strategy_state()
        await main._resume_active_workers()
        return engine_manager.running_workers()
    assert asyncio.run(boot()) == [] and asyncio.run(_status()) == "scanning"
    nothing_happened(quiet)
    listed = TestClient(main.app).get("/api/strategies").json()["strategies"]
    assert EDGE not in [s["key"] for s in listed]
