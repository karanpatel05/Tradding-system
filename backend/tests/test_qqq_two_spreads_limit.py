"""Main may trade two spreads, range-edge one: what the saved numbers do, before the user changes them,
after, and on a version that is gone back to."""
from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app import qqq_keys
from app.broker import account_mode as am
from app.db import base
from app.db.models import StrategyCap
from app.qqq_keys import QQQ_BOTH as BOTH
from app.services import qqq_pair, strategy_caps
from app.strategies.qqq_range_edge import gate

MAIN, EDGE = "qqq_credit_spread", "qqq_range_edge"


@pytest_asyncio.fixture
async def saved(monkeypatch):
    """Saves these numbers as the dashboard does and gives what the entries then read."""
    await base.init_db()
    before = am.db_caps()
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(am, "env_cap", lambda _key: None)

    async def save(**caps):
        async with base.session_scope() as db:
            await db.execute(delete(StrategyCap))
            db.add_all(StrategyCap(key=k, cap=v) for k, v in caps.items())
        await strategy_caps.refresh()
        known, both = await gate.Facts().both_limit()
        assert known
        return am.capped(MAIN, 9), am.capped(EDGE, 9), both
    yield save
    am.set_db_caps(before)
    async with base.session_scope() as db:
        await db.execute(delete(StrategyCap))


@pytest.mark.asyncio
@pytest.mark.parametrize("caps, want", [
    ({}, (1, 0, 1)), ({MAIN: 1, EDGE: 1}, (1, 1, 1)), ({MAIN: 1, EDGE: 1, BOTH: 2}, (1, 1, 2)),
    # With 2 for main and nothing saved for both, both follows main: range-edge gets no place.
    ({MAIN: 2, EDGE: 1}, (2, 1, 2)), ({MAIN: 2, EDGE: 1, BOTH: 2}, (2, 1, 2)), ({MAIN: 2, EDGE: 1, BOTH: 3}, (2, 1, 3)),
    # A higher number saved before counts at once when the most goes up.
    ({MAIN: 10, EDGE: 10, BOTH: 20}, (2, 1, 3)), ({MAIN: 0, EDGE: 1, BOTH: 3}, (0, 1, 3))])
async def test_what_the_saved_numbers_give(saved, caps, want):
    assert await saved(**caps) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("caps, want", [
    ({MAIN: 2, EDGE: 1, BOTH: 3}, (1, 1, 2)), ({MAIN: 2, EDGE: 1}, (1, 1, 1)), ({MAIN: 2}, (1, 0, 1))])
async def test_a_version_that_allows_one_each_cuts_them_by_itself(saved, monkeypatch, caps, want):
    """The version before has the same code with 1 for each."""
    monkeypatch.setattr(qqq_keys, "QQQ_MOST", {MAIN: 1, EDGE: 1})
    assert await saved(**caps) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("both, room", [(None, 0), (2, 0), (3, 1)])
async def test_the_page_says_that_range_edge_has_no_place_until_both_is_three(saved, monkeypatch, both, room):
    await saved(**{MAIN: 2, EDGE: 1, **({BOTH: both} if both else {})})

    async def today(key, _day):
        return ("entering", {"sized_qty": 2}) if key == MAIN else None

    async def on(_key):
        return False
    monkeypatch.setattr(qqq_pair, "_today", today)
    monkeypatch.setattr(qqq_pair, "_switched_on", on)
    p = await qqq_pair.pair(am.db_caps())
    assert (p["limit"], p["used_by_main"], p["room"], p["follows_main"]) == (both or 2, 2, room, both is None)
