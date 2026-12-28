"""POST /api/kill only says that Emergency stop was removed. Nothing is sent, paused or saved, and what
an earlier press left behind is still finished."""
from __future__ import annotations

import ast
import asyncio
import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.broker import ledger
from app.db import base
from app.engine.manager import engine_manager
from app.routers import dashboard
from app.strategies.qqq_credit_spread import expiry
from tests.qqq_alpaca_day import KEY, open_day
from tests.test_app_login import ORIGIN, app, client, login, password  # noqa: F401
from tests.test_kill_hold_to_expiry import broker  # noqa: F401
from tests.test_kill_shares_at_open import OPEN_05, _at, premarket_kill

SAID = {"detail": "Emergency stop was removed. Pause the strategy here, then close its position at Alpaca."}


def test_behind_the_login_it_only_answers(client, password):                              # noqa: F811
    assert client.post("/api/kill", headers=ORIGIN).status_code == 401
    login(client)
    assert client.post("/api/kill").status_code == 403                         # no Origin, as before
    for _ in range(2):
        r = client.post("/api/kill", headers=ORIGIN)
        assert r.status_code == 410 and r.json() == SAID


async def press() -> tuple[int, dict]:
    """The route's own function; the test above goes through the web address."""
    route, = [r for r in dashboard.router.routes if r.path == "/api/kill"]
    with pytest.raises(HTTPException) as refused:
        await route.endpoint()
    return refused.value.status_code, {"detail": refused.value.detail}


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
async def test_with_a_spread_held_nothing_is_sent_paused_or_saved(monkeypatch, tmp_path):
    monkeypatch.setattr("app.engine.trader_lock.is_observer", lambda: False)
    ledger.reset_history_cache()
    day = await open_day(monkeypatch, tmp_path)
    await day.until(11, 0)
    assert (await day.session())["status"] == "open"

    async def work():
        await asyncio.Event().wait()
    await engine_manager.start_worker(KEY, work())

    def everything():
        with sqlite3.connect(tmp_path / "day.db") as db:
            return list(db.iterdump())
    asked, alerts, before = [], list(day.alerts), everything()
    real = type(day.alpaca)._answer
    monkeypatch.setattr(type(day.alpaca), "_answer", lambda self, req: asked.append(req) or real(self, req))
    try:
        assert await press() == (410, SAID)
        assert asked == [] and day.alerts == alerts and everything() == before
        assert engine_manager.is_running(KEY)
    finally:
        await engine_manager.stop_worker(KEY)
        await base.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("armed")
async def test_an_earlier_press_is_still_finished(broker, monkeypatch):                     # noqa: F811
    """Pressed before the open with delivered shares, then the update, then somebody calls the old
    address: the shares are sold at the open all the same, once."""
    await premarket_kill(broker, monkeypatch)
    assert await press() == (410, SAID)
    assert broker["writes"] == []
    _at(monkeypatch, OPEN_05)
    await expiry.reconcile_pending_qqq_expiries(now=OPEN_05)
    assert [w[2]["qty"] for w in broker["writes"]] == ["100"]
    assert await press() == (410, SAID)
    await expiry.reconcile_pending_qqq_expiries(now=OPEN_05)
    assert len(broker["writes"]) == 1


def test_nothing_in_the_app_presses_it_any_more():
    """Only the unreachable function itself calls these."""
    root, found = Path(dashboard.__file__).resolve().parents[1], set()
    for f in root.rglob("*.py"):
        tree = ast.parse(f.read_text())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    name = getattr(n.func, "attr", getattr(n.func, "id", ""))
                    if name in ("kill_all", "flatten_all", "kill_switch", "_kill_nothing_sent"):
                        found.add((f.relative_to(root).as_posix(), fn.name, name))
    assert found == {("routers/dashboard.py", "kill_switch", "kill_all"),
                     ("routers/dashboard.py", "kill_switch", "_kill_nothing_sent"),
                     ("routers/dashboard.py", "_kill_nothing_sent", "kill_all")}
    lines = Path(dashboard.__file__).read_text().splitlines()
    assert lines.count("EMERGENCY_STOP_REMOVED = True") == 1        # what range-edge's switch looks for
    assert [r.endpoint.__name__ for r in dashboard.router.routes if r.path == "/api/kill"] == [
        "emergency_stop_gone"]
