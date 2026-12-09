"""The XSP fly's entry combo is sent with position_intent="open" (ADR-0010 step 4b), so
the order layer skips its full order-history ledger scan before each POST; any other
combo, or one with a leg not marked to open, keeps the full check, and single legs
(closes, stops, unwinds) never pass it. Pure: the order layer is stubbed, nothing sent.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_oi.db ../.venv/bin/python -m pytest tests/test_xsp_open_intent.py
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app.broker import orders
from app.strategies.iron_fly import store
from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor, AlpacaPort

D = date(2026, 12, 9)
OCC = {"short_call": "XSP261209C00727000", "short_put": "XSP261209P00727000",
       "long_call": "XSP261209C00737000", "long_put": "XSP261209P00717000"}
ACTION = {"short_call": "SELL", "short_put": "SELL", "long_call": "BUY", "long_put": "BUY"}


def _legs():
    return [{"role": r, "action": ACTION[r], "occ": OCC[r], "symbol": OCC[r]} for r in OCC]


@pytest.fixture
def port(monkeypatch):
    calls = {"combo": [], "single": []}

    async def combo(*a, **kw):
        calls["combo"].append(kw)
        return {"transmitted": True, "order_id": "o1", "ref": "r1"}

    async def single(*a, **kw):
        calls["single"].append(kw)
        return {"transmitted": True, "order_id": "o2", "ref": "r2"}

    async def session(key, d):
        return {"close_time": datetime(2026, 12, 9, 16, 0)}
    monkeypatch.setattr(orders, "submit_combo_order", combo)
    monkeypatch.setattr(orders, "submit_option_order", single)
    monkeypatch.setattr(store, "get_session", session)
    p = AlpacaPort("xsp_iron_fly")
    monkeypatch.setattr(p, "routing_block", lambda: None)
    return p, calls


@pytest.mark.asyncio
async def test_the_entry_combo_states_open_so_the_ledger_scan_is_skipped(port):
    p, calls = port
    body = AlpacaFlyExecutor.combo_body(_legs(), 11, 5.11)
    assert all(x["position_intent"].endswith("_to_open") for x in body["legs"])
    out = await p.submit(body, "fly_open", 11)
    assert out["transmitted"] and calls["combo"][0]["position_intent"] == "open"


@pytest.mark.asyncio
async def test_a_combo_with_any_closing_leg_or_another_intent_keeps_the_full_check(port):
    p, calls = port
    body = AlpacaFlyExecutor.combo_body(_legs(), 1, 5.11)
    body["legs"][0]["position_intent"] = "buy_to_close"
    await p.submit(body, "fly_open", 1)
    await p.submit(AlpacaFlyExecutor.combo_body(_legs(), 1, 5.11), "fly_close", 1)
    assert [c["position_intent"] for c in calls["combo"]] == [None, None]


@pytest.mark.asyncio
async def test_single_legs_never_pass_the_combo_open_flag(port):
    p, calls = port
    leg = _legs()[0]
    body, intent = AlpacaFlyExecutor.single_body(leg, "BUY", 11, 6.20)
    await p.submit(body, f"leg_{intent}", 11)
    assert calls["combo"] == [] and calls["single"][0]["position_intent"] == "buy_to_close"
