"""ADR-0032, phase 2a: the app's QQQ spreads in one list, off by default, and the limit for
all of them together. Only main trades, so its and XSP's caps, shares and sizes must be what
they were. A range-edge that trades exists only in these tests."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime
from itertools import product
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app import main as app_main
from app import qqq_keys
from app.broker import account_mode as am
from app.config import get_settings
from app.db.base import init_db, session_scope
from app.db.models import (FundAllocation, FundSnapshot, QqqSpreadSession, SettingsAudit, StrategyCap,
                           StrategyState)
from app.services import fund_allocation as fa
from app.services import journal, qqq_pair, strategy_caps
from app.strategies import registry
from app.strategies.base import ComingSoonStrategy
from tests._subprocess import run_python
from tests.test_live_caps import _fast_scrypt, alerts, client, live, put  # noqa: F401  (fixtures)

XSP, QQQ, EDGE, BOTH = "xsp_iron_fly", "qqq_credit_spread", "qqq_range_edge", qqq_keys.QQQ_BOTH
TODAY = date(2026, 12, 21)
ET = ZoneInfo("America/New_York")
BEFORE = json.loads((Path(__file__).parent / "fixtures" / "caps_shares_sizes.json").read_text())


async def _wipe():
    async with session_scope() as db:
        for model in (StrategyCap, SettingsAudit, FundAllocation, FundSnapshot):
            await db.execute(delete(model))
        await db.execute(delete(QqqSpreadSession).where(QqqSpreadSession.session_date == TODAY))
        await db.execute(delete(StrategyState).where(StrategyState.key.in_((EDGE, QQQ))))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    asyncio.run(init_db())
    asyncio.run(_wipe())
    monkeypatch.setattr("app.services.strategy_summary.today_et", lambda *a: TODAY)
    monkeypatch.setattr(strategy_caps, "_today_et", lambda: TODAY)
    before = am.db_caps()
    yield
    am.set_db_caps(before)
    asyncio.run(_wipe())


@pytest.fixture
def only_main(monkeypatch):
    """The list as it was before range-edge."""
    monkeypatch.setattr(qqq_keys, "QQQ_KEYS", (QQQ,))
    monkeypatch.setattr(am, "CAP_KEYS", (XSP, QQQ))
    monkeypatch.delitem(fa.UNIT_CAPITAL, EDGE)


@pytest.fixture
def no_most(monkeypatch):
    """As once an entry that fills in parts is recorded part by part."""
    monkeypatch.setattr(qqq_keys, "QQQ_MOST", None)


@pytest.fixture
def edge(monkeypatch):
    """Range-edge with a cap and a share, off by default, as when it is finished."""
    made = ComingSoonStrategy(key=EDGE, name="Made-up edge")
    made.ready = made.off_by_default = True
    monkeypatch.setitem(registry._STRATEGIES, EDGE, made)
    monkeypatch.setattr(qqq_keys, "QQQ_KEYS", (QQQ, EDGE))
    monkeypatch.setattr(am, "CAP_KEYS", (XSP, QQQ, EDGE))
    monkeypatch.setitem(fa.UNIT_CAPITAL, EDGE, 1000.0)
    monkeypatch.setitem(fa.UNIT_LABEL, EDGE, "spread")
    monkeypatch.setitem(strategy_caps.UNIT, EDGE, ("spread", "spreads"))
    monkeypatch.setattr(app_main, "_CAP_PATH", re.compile(r"/api/strategies/\w+/cap"))
    state(QQQ, "scanning")                       # main is on


def day(key, status, **data):
    async def add():
        async with session_scope() as db:
            await db.execute(delete(QqqSpreadSession).where(
                QqqSpreadSession.strategy_key == key, QqqSpreadSession.session_date == TODAY))
            db.add(QqqSpreadSession(strategy_key=key, session_date=TODAY, status=status, data=data))
    asyncio.run(add())


def state(key, status):
    async def add():
        async with session_scope() as db:
            await db.execute(delete(StrategyState).where(StrategyState.key == key))
            db.add(StrategyState(key=key, name=key, status=status))
    asyncio.run(add())


# --- today's answers don't move ----------------------------------------------------------------
CAPS = {"none saved": {}, "0 and 1": {XSP: 0, QQQ: 1}, "4 and 10": {XSP: 4, QQQ: 10},
        "only xsp": {XSP: 2}, "not read": None}
ENV = {"no env": (None, None), "env 2 and 3": (2, 3), "env 0 and 1": (0, 1)}
SHARES = {"none saved": {}, "0 and 100": {XSP: 0.0, QQQ: 100.0}, "60 and 40": {XSP: 60.0, QQQ: 40.0},
          "only qqq": {QQQ: 100.0}}


@pytest.fixture(params=["only main", "with a second spread"])
def either(request):
    request.getfixturevalue("only_main" if request.param == "only main" else "edge")


def test_mains_and_xsps_caps_are_what_they_were(monkeypatch, either, no_most):
    """The answers were written down with the code before this change."""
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
def test_mains_and_xsps_shares_and_sizes_are_what_they_were(monkeypatch, either, name, no_most):
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(get_settings(), "xsp_fly_max_flies", None)
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", None)

    async def go():
        async with session_scope() as db:
            for k, v in SHARES[name].items():
                db.add(FundAllocation(strategy_key=k, percent=v))
        percents, saved = await fa.get_percents()
        others = [k for k in percents if k != EDGE]
        assert [percents[XSP], percents[QQQ], saved, others] == BEFORE["shares"][name]
        assert percents.get(EDGE, 0.0) == 0.0
        for equity, cn in product((800.0, 12345.67, 54321.0), ("none saved", "0 and 1", "4 and 10")):
            async def read(equity=equity):
                return equity

            async def refresh(cn=cn):
                am.set_db_caps(CAPS[cn])
            monkeypatch.setattr(fa, "read_equity", read)
            monkeypatch.setattr(strategy_caps, "refresh", refresh)
            async with session_scope() as db:
                await db.execute(delete(FundSnapshot))
            got = []
            for k in (XSP, QQQ):
                f = await fa.fund_sizing(k, TODAY)
                got += [f.fund, f.position, f.percent]
            assert got == BEFORE["sizes"][f"{name} | {equity:g} | {cn}"]
            if EDGE in percents:
                assert (await fa.fund_sizing(EDGE, TODAY)).position == 0
    asyncio.run(go())


def test_main_trades_two_at_most_and_range_edge_one(monkeypatch, edge):
    """Every answer from before, with QQQ's live cap cut to 2. XSP and paper aren't touched, and a
    strategy that isn't listed gets nothing."""
    assert qqq_keys.QQQ_MOST == {QQQ: 2, EDGE: 1}
    s = get_settings()
    for mode, (cn, caps), (en, env) in product((True, False), CAPS.items(), ENV.items()):
        monkeypatch.setattr(am, "is_live", lambda mode=mode: mode)
        monkeypatch.setattr(s, "xsp_fly_max_flies", env[0])
        monkeypatch.setattr(s, "qqq_spread_max_spreads", env[1])
        am.set_db_caps(caps)
        xsp, qqq, xsp7, qqq7 = BEFORE["caps"][f"{'live' if mode else 'paper'} | {cn} | {en}"]
        if mode:
            qqq, qqq7 = min(qqq, 2), min(qqq7, 2)
        assert [am.strategy_cap(XSP), am.strategy_cap(QQQ), am.capped(XSP, 7), am.capped(QQQ, 7)] == [
            xsp, qqq, xsp7, qqq7]
    monkeypatch.setattr(am, "is_live", lambda: True)
    am.set_db_caps({EDGE: 5, BOTH: 9})
    assert am.strategy_cap(EDGE) == 1 and qqq_pair.saved_limit(am.db_caps()) == 3
    am.set_db_caps({QQQ: 1})                             # the saved cap still decides below that
    assert am.strategy_cap(QQQ) == am.capped(QQQ, 7) == 1
    monkeypatch.setattr(qqq_keys, "QQQ_MOST", {QQQ: 2})
    am.set_db_caps({EDGE: 5})
    assert am.strategy_cap(EDGE) == 0


def test_the_cap_address_refuses_more_than_the_most(client, alerts, edge):        # noqa: F811
    for key, was, most in ((QQQ, 1, 2), (EDGE, 0, 1), (BOTH, None, 3)):
        r = put(client, key, most + 1, was)
        assert r.status_code == 422 and r.json()["detail"].startswith(f"At most {most} "), key
    assert put(client, BOTH, 2, None).status_code == 200 == put(client, EDGE, 1, 0).status_code
    assert put(client, XSP, 5, 1).status_code == 200


@pytest.mark.parametrize("cap", [0, 1])
def test_a_higher_cap_saved_before_can_still_be_changed(client, alerts, cap):      # noqa: F811
    """Shown and used as 2. Saving 0 must work at once, and saving 1 must replace the stored
    number, or it would come back when the limit is lifted."""
    async def saved(value=None):
        async with session_scope() as db:
            if value is not None:
                db.add(StrategyCap(key=QQQ, cap=value))
                return None
            return (await db.get(StrategyCap, QQQ)).cap
    asyncio.run(saved(10))
    assert client.get(f"/api/strategies/{QQQ}/cap").json()["cap"] == 2
    r = put(client, QQQ, cap, 2)
    assert r.status_code == 200 and r.json()["cap"] == cap and am.strategy_cap(QQQ) == cap
    assert asyncio.run(saved()) == cap
    hist = client.get(f"/api/strategies/{QQQ}/cap/history").json()
    assert (hist[0]["old"], hist[0]["new"]) == (10, cap) and any(f"cap 10 → {cap} a day" in m for _, m, _ in alerts)


# --- off by default, and unknown -------------------------------------------------------------------
@pytest.mark.parametrize("is_live", [True, False])
def test_off_by_default_has_no_cap_and_no_share_until_the_user_saves_them(monkeypatch, edge, no_most, is_live):
    monkeypatch.setattr(am, "is_live", lambda: is_live)
    for caps in ({}, {XSP: 4, QQQ: 10}, None):
        am.set_db_caps(caps)
        assert am.strategy_cap(EDGE) == 0 and am.capped(EDGE, 5) == 0
    am.set_db_caps({EDGE: 2})
    assert am.strategy_cap(EDGE) == (2 if is_live else 0)          # paper ignores the table


@pytest.mark.parametrize("is_live", [True, False])
def test_a_key_that_isnt_listed_has_cap_0_not_no_cap(monkeypatch, is_live):
    monkeypatch.setattr(am, "is_live", lambda: is_live)
    am.set_db_caps({EDGE: 5, BOTH: 5, "other": 5})
    assert am.strategy_cap("other") == 0 == am.strategy_cap("") == am.strategy_cap(BOTH)
    monkeypatch.setattr(am, "CAP_KEYS", (XSP, QQQ, "other"))      # listed, but no such strategy
    am.set_db_caps({})
    assert am.strategy_cap("other") == 0


def test_only_range_edge_is_off_by_default():
    assert [s.key for s in registry.list_strategies() if s.off_by_default] == [EDGE]
    assert qqq_keys.QQQ_KEYS == (QQQ, EDGE) and am.CAP_KEYS == (XSP, QQQ, EDGE)


def test_without_range_edge_its_saved_days_still_count(monkeypatch, only_main):
    """Going back from a version that traded it must not lose its days (ADR-0032, rollback)."""
    assert qqq_keys.QQQ_RECORD_KEYS == (QQQ, EDGE)
    assert EDGE not in fa.UNIT_CAPITAL and EDGE not in fa.listed_keys()
    for is_live, caps in product((True, False), ({}, {EDGE: 5}, None)):
        monkeypatch.setattr(am, "is_live", lambda is_live=is_live: is_live)
        am.set_db_caps(caps)
        assert am.strategy_cap(EDGE) == 0


def test_after_a_restart_the_second_cap_is_0_until_its_saved_row_is_read(live, edge, no_most):   # noqa: F811
    async def go():
        async with session_scope() as db:
            db.add(StrategyCap(key=EDGE, cap=2))
        am.set_db_caps(None)                                       # a new process
        first = am.strategy_cap(EDGE)
        await strategy_caps.refresh()
        read = am.strategy_cap(EDGE)
        async with session_scope() as db:
            await db.execute(delete(StrategyCap))
        am.set_db_caps(None)
        await strategy_caps.refresh()
        return first, read, am.strategy_cap(EDGE)
    assert asyncio.run(go()) == (0, 2, 0)


# --- one list ---------------------------------------------------------------------------------------
READS_THE_LIST = """
import sys
from app import qqq_keys
print("ALONE", sorted(m for m in sys.modules if m.startswith("app")))
qqq_keys.QQQ_KEYS = ("qqq_credit_spread", "made_up")
from app.auth import session as auth
from app.broker import account_mode as am
from app.main import _CAP_PATH
from app.services import fee_display, fund_allocation as fa, strategy_caps as sc, strategy_positions as sp
assert am.CAP_KEYS == ("xsp_iron_fly", "qqq_credit_spread", "made_up")
assert {"made_up", "qqq_both"} <= auth.MONITOR_KEYS and "made_up" in sp.QQQ_KEYS
assert "made_up" in fee_display.FEES_BOOKED_AT_CLOSE
assert fa.UNIT_CAPITAL["made_up"] == 1000 and fa.UNIT_LABEL["made_up"] == "spread"
assert sc.UNIT["made_up"] == sc.UNIT["qqq_both"] == ("spread", "spreads")
for key, ok in (("made_up", 1), ("qqq_both", 1), ("xsp_iron_fly", 1), ("other", 0), ("made_up/x", 0)):
    assert bool(_CAP_PATH.fullmatch(f"/api/strategies/{key}/cap")) == bool(ok), key
print("OK")
"""


def test_one_more_key_reaches_every_reader_and_the_list_loads_nothing(tmp_path):
    out = run_python(READS_THE_LIST, DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/own.db")
    assert "ALONE ['app', 'app.qqq_keys']" in out.stdout and "OK" in out.stdout, out.stderr[-1500:]


# Files that still name main by its key. Each has a reason; the list may only get shorter.
STILL_NAMES_MAIN = {
    # Emergency stop, removed on its own later
    "engine/kill_share_close.py", "engine/kill_prices.py", "routers/dashboard.py",
    # main itself: its own settings, name, page and Backtests entry
    "qqq_keys.py", "broker/account_mode.py", "services/strategy_caps.py", "routers/qqq_spread.py",
    "services/qqq_backtest_report.py", "strategies/qqq_credit_spread/strategy.py",
    "strategies/qqq_credit_spread/runner.py",          # phase 3b
    # the switch reads its list of both keys as text (BOOKS_CLOSES_FOR)
    "strategies/qqq_credit_spread/hand_closes.py",
}


def test_no_other_file_names_main_as_the_qqq_strategy():
    root = Path(am.__file__).resolve().parents[1]
    named = {str(f.relative_to(root)) for f in root.rglob("*.py")
             if re.search(r"""["']qqq_credit_spread["']""", f.read_text())}
    assert named == {f for f in STILL_NAMES_MAIN if (root / f).exists()}


# --- the limit for both ------------------------------------------------------------------------------
def test_while_only_main_trades_there_is_no_limit_for_both(client, only_main):       # noqa: F811
    assert client.get(f"/api/strategies/{QQQ}/cap").json()["pair"] is None
    assert "pair" not in client.get(f"/api/strategies/{XSP}/cap").json()
    assert client.get(f"/api/strategies/{BOTH}/cap").status_code == 404
    assert put(client, BOTH, 3, None).status_code == 404


def test_the_limit_follows_main_until_it_is_saved(client, alerts, edge, no_most):          # noqa: F811
    assert put(client, QQQ, 3, 1).status_code == 200
    first = client.get(f"/api/strategies/{BOTH}/cap").json()
    assert (first["cap"], first["source"], first["fund_units"], first["unit"]) == (
        None, "main", None, "spreads per day")
    assert (first["pair"]["limit"], first["pair"]["follows_main"], first["pair"]["known"]) == (3, True, True)
    assert put(client, BOTH, 3, 3).status_code == 409              # what it follows isn't its own cap
    saved = put(client, BOTH, 3, None)                             # main's number, but now its own
    assert saved.status_code == 200 and saved.json()["cap"] == 3 and saved.json()["source"] == "saved"
    assert put(client, QQQ, 1, 3).status_code == 200
    for key in (QQQ, EDGE, BOTH):
        pair = client.get(f"/api/strategies/{key}/cap").json()["pair"]
        assert (pair["key"], pair["limit"], pair["follows_main"]) == (BOTH, 3, False)
    again = put(client, BOTH, 4, None)
    assert again.status_code == 409 and again.json()["cap"] == 3
    hist = client.get(f"/api/strategies/{BOTH}/cap/history").json()
    assert [(h["old"], h["new"]) for h in hist] == [(None, 3)]
    assert any("Both QQQ spreads' cap none → 3 a day" in m for _, m, _ in alerts)


def test_the_limit_never_changes_a_strategys_own_cap(client, alerts, edge):       # noqa: F811
    put(client, BOTH, 0, None)
    assert am.strategy_cap(QQQ) == 1 and am.strategy_cap(XSP) == 1 and am.strategy_cap(EDGE) == 0


def test_the_second_spread_starts_at_0_and_is_saved_like_any_cap(client, alerts, edge, no_most):   # noqa: F811
    first = client.get(f"/api/strategies/{EDGE}/cap").json()
    assert (first["cap"], first["source"]) == (0, "default")
    assert put(client, EDGE, 2, 0).json()["cap"] == 2 and am.strategy_cap(EDGE) == 2


def test_the_limit_applies_until_the_second_spread_has_sized(monkeypatch, client, edge):   # noqa: F811
    monkeypatch.setattr(am, "_sized", {})
    am.note_entry_sized(QQQ, TODAY)
    assert client.get(f"/api/strategies/{BOTH}/cap").json()["applies"] == "today's entry"
    am.note_entry_sized(EDGE, TODAY)
    assert client.get(f"/api/strategies/{BOTH}/cap").json()["applies"] == "next entry"


@pytest.mark.parametrize("status, data, when", [
    ("pending", {"sized_qty": 1, "entry_waiting": {"kind": "gate"}}, "today's entry"),
    ("entering", {"sized_qty": 1}, "next entry"), ("open", {"sized_qty": 1}, "next entry")])
def test_the_limit_still_counts_today_while_the_second_spread_waits(monkeypatch, client, edge, status, data, when):   # noqa: F811
    """It was sized and saved its wait, but asks for the room only once the wait is over."""
    monkeypatch.setattr(am, "_sized", {})
    monkeypatch.setattr(strategy_caps, "_now_et", lambda: datetime(TODAY.year, TODAY.month, TODAY.day, 11, 0, tzinfo=ET))
    am.note_entry_sized(EDGE, TODAY)
    day(EDGE, status, **data)
    assert client.get(f"/api/strategies/{BOTH}/cap").json()["applies"] == when


def pair(monkeypatch, caps, units=None, is_live=True):
    monkeypatch.setattr(am, "is_live", lambda: is_live)

    async def fund(key, d):
        return (units or {}).get(key)
    monkeypatch.setattr(fa, "fund_units", fund)
    return asyncio.run(qqq_pair.pair(caps))


def numbers(p):
    return p["limit"], p["used_by_main"], p["room"], p["max_loss_today"]


def test_the_pairs_numbers_through_a_day(monkeypatch, edge, no_most):
    caps, units = {QQQ: 2, EDGE: 3, BOTH: 4}, {QQQ: 5, EDGE: 5}
    # before the entry, the second one off: main can lose both spreads' whole width
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 200)
    state(EDGE, "scanning")                                    # on: the room left, not its cap of 3
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 400)
    state(EDGE, "stopped")
    day(EDGE, "pending", sized_qty=2)                          # off before it sent anything
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 200)
    day(EDGE, "entering", sized_qty=2)                         # off with its entry still working
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 400)
    day(EDGE, "pending")
    state(EDGE, "scanning")
    day(QQQ, "entering", sized_qty=2, entry_quantity=1, filled_credit=0.30, entry_working=True)
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 370)         # 70 + 100 + 200
    day(QQQ, "open", sized_qty=2, entry_quantity=2, filled_credit=0.30)
    day(EDGE, "open", sized_qty=1, entry_quantity=1, filled_credit=0.05)
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 235)         # 140 + 95
    state(EDGE, "stopped")                                     # switched off, still held
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 235)
    day(QQQ, "skipped", sized_qty=2)
    assert numbers(pair(monkeypatch, caps, units)) == (4, 0, 4, 95)


def test_main_alone_can_use_up_the_limit_but_is_never_reduced(monkeypatch, edge, no_most):
    state(EDGE, "scanning")
    p = pair(monkeypatch, {QQQ: 3, EDGE: 3, BOTH: 2}, {QQQ: 9, EDGE: 9})
    assert numbers(p) == (2, 3, 0, 300)


def test_main_switched_off_uses_nothing_unless_it_sent_something(monkeypatch, edge, no_most):
    caps, units = {QQQ: 2, EDGE: 3, BOTH: 4}, {QQQ: 5, EDGE: 5}
    state(QQQ, "stopped")
    assert numbers(pair(monkeypatch, caps, units)) == (4, 0, 4, 0)
    day(QQQ, "pending", sized_qty=2)
    assert numbers(pair(monkeypatch, caps, units)) == (4, 0, 4, 0)
    day(QQQ, "open", sized_qty=2, entry_quantity=2, filled_credit=0.30)       # still held
    assert numbers(pair(monkeypatch, caps, units)) == (4, 2, 2, 140)


@pytest.mark.parametrize("data, used, room, loss", [
    ({"lost": [{"ref": "R1"}]}, 2, 0, 200),                  # may still turn up: it counts in full
    ({"late_filled": 1}, 1, 1, 100),                          # turned up filled: held at Alpaca
    ({}, 0, 2, 0)])                                           # never came, or cancelled without a fill
def test_a_lost_order_of_main_counts_as_long_as_it_may_be_held(monkeypatch, edge, no_most, data, used, room, loss):
    day(QQQ, "skipped", sized_qty=2, **data)
    assert numbers(pair(monkeypatch, {QQQ: 2, BOTH: 2}, {QQQ: 5})) == (2, used, room, loss)


@pytest.mark.parametrize("sized, held, late, used, loss", [
    (1, 1, 1, 1, 70),              # the one spread is booked as held AND was found late: it is one
    (2, 1, 1, 2, 170), (2, 2, 1, 2, 140)])
def test_a_spread_booked_as_held_and_found_late_counts_once(monkeypatch, edge, no_most, sized, held, late, used, loss):
    from app.strategies.qqq_range_edge import entry_rules
    data = {"sized_qty": sized, "entry_quantity": held, "filled_credit": 0.30, "late_filled": late}
    day(QQQ, "open", **data)
    p = pair(monkeypatch, {QQQ: 2, BOTH: 4}, {QQQ: 5})
    assert (p["used_by_main"], p["max_loss_today"]) == (used, loss)
    now = datetime(TODAY.year, TODAY.month, TODAY.day, 11, 0, tzinfo=ET)
    main = entry_rules.Main("open", data, True, now)
    assert main.uses(now) == used and main.unfilled(now) == 0        # the gate: the limit, and the money


def test_the_largest_loss_follows_the_spreads_width(monkeypatch, edge, no_most):
    wide = {"short_strike": 650, "long_strike": 648}
    day(QQQ, "entering", sized_qty=3, entry_quantity=1, filled_credit=0.30, signal=wide)
    assert numbers(pair(monkeypatch, {QQQ: 3}))[3] == 570                    # 170 + 2 x 200
    from app.strategies.qqq_credit_spread import logic
    monkeypatch.setattr(logic, "WIDTH", 2.0)
    day(QQQ, "pending")
    assert numbers(pair(monkeypatch, {QQQ: 3}, {QQQ: 1}))[3] == 200


def test_when_the_caps_cant_be_read_nothing_is_sized(monkeypatch, edge):
    state(EDGE, "scanning")
    am.set_db_caps(None)
    assert pair(monkeypatch, am.db_caps())["known"] is False
    assert am.strategy_cap(EDGE) == 0 == am.capped(EDGE, 5) == am.strategy_cap(QQQ)


def test_what_isnt_known_is_null_never_0(monkeypatch, edge, no_most):
    p = pair(monkeypatch, None)                                              # caps not readable
    assert p == {"key": BOTH, "known": False, "limit": None, "follows_main": None,
                 "used_by_main": None, "room": None, "max_loss_today": None}
    p = pair(monkeypatch, {QQQ: 2}, {})                                      # no size to be had
    assert numbers(p) == (2, None, None, None) and p["known"]
    day(QQQ, "open", sized_qty=1, entry_quantity=1)                          # filled, price unknown
    assert numbers(pair(monkeypatch, {QQQ: 2}, {})) == (2, 1, 1, None)

    async def broken(key, d):
        raise OSError("made up")
    monkeypatch.setattr(qqq_pair, "_today", broken)
    assert numbers(pair(monkeypatch, {QQQ: 2}, {})) == (2, None, None, None)


def test_paper_has_no_saved_limit(monkeypatch, edge, no_most):
    monkeypatch.setattr(get_settings(), "qqq_spread_max_spreads", None)
    p = pair(monkeypatch, {BOTH: 3}, {QQQ: 4}, is_live=False)
    assert p["known"] and p["follows_main"] and numbers(p)[:3] == (None, 4, None)


# --- the money split ---------------------------------------------------------------------------------
def test_a_split_saved_without_range_edge_leaves_its_share_alone():
    async def go():
        first = await fa.save_percents({XSP: 40.0, QQQ: 60.0})                # an old page: two strategies
        named = await fa.save_percents({XSP: 40.0, QQQ: 40.0, EDGE: 20.0})
        with pytest.raises(fa.AllocationError, match="120.00"):               # its 20% still counts
            await fa.save_percents({XSP: 40.0, QQQ: 60.0})
        with pytest.raises(fa.AllocationError, match="Missing percentage for: xsp_iron_fly"):
            await fa.save_percents({QQQ: 80.0, EDGE: 20.0})
        return first, named, (await fa.get_percents())[0]
    first, named, now = asyncio.run(go())
    assert first == {QQQ: 60.0, XSP: 40.0, EDGE: 0.0} and now == named == {QQQ: 40.0, XSP: 40.0, EDGE: 20.0}


@pytest.mark.parametrize("saved, counted", [
    ({XSP: 0.0, QQQ: 100.0, EDGE: 40.0}, {XSP: 0.0, QQQ: 100.0, EDGE: 0.0}),     # saved in an older version
    ({XSP: 30.0, QQQ: 50.0, EDGE: 40.0}, {XSP: 30.0, QQQ: 50.0, EDGE: 20.0}),
    ({XSP: 30.0, QQQ: 50.0, EDGE: 20.0}, {XSP: 30.0, QQQ: 50.0, EDGE: 20.0})])
def test_range_edge_only_gets_what_the_others_shares_leave(saved, counted):
    async def go():
        async with session_scope() as db:
            await db.execute(delete(FundAllocation))
            for k, v in saved.items():
                db.add(FundAllocation(strategy_key=k, percent=v))
        try:
            return (await fa.get_percents())[0], fa.known_percent(EDGE)
        finally:
            async with session_scope() as db:
                await db.execute(delete(FundAllocation))
    assert asyncio.run(go()) == (counted, counted[EDGE])


# --- the Journal ------------------------------------------------------------------------------------
def test_two_held_spreads_each_show_their_own_provisional_loss(edge):
    async def go():
        async with session_scope() as db:
            for key, pnl in ((QQQ, -75.08), (EDGE, -96.04)):
                db.add(QqqSpreadSession(strategy_key=key, session_date=TODAY, status="expiry_pending",
                                        realized_pnl=pnl, data={"provisional_pnl": {"pnl": pnl}}))
        (cal,), detail = await journal.get_calendar(TODAY, TODAY), await journal.get_day_detail(TODAY)
        return cal, detail
    for view in asyncio.run(go()):
        assert (view["realized_pnl"], view["provisional_pnl"], view["pnl_status"]) == (
            -171.12, -171.12, "provisional")
        rows = {r["key"]: (r["pnl"], r["provisional_pnl"], r["status"]) for r in view["by_strategy"]}
        assert rows == {QQQ: (-75.08, -75.08, "provisional"), EDGE: (-96.04, -96.04, "provisional")}
