"""Real server answers for a made-up day with both QQQ spreads, for the dashboard's tests.

Not a test of its own and not collected: OUT=<file.json> pytest tests/make_range_edge_answers.py
Range-edge is taken as switched on here (``NOT_READY`` empty). Clock, prices, equity: made up."""
from __future__ import annotations

import json
import os
from datetime import timezone

import pytest

from app.engine.manager import engine_manager
from app.strategies.qqq_credit_spread import logic as L
from tests.qqq_alpaca_day import _pinned
from tests.qqq_two_day import DAY, EDGE, LEGS, MAIN, WHO, two_day

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]


async def _answers(day, paths=("list", "detail", "live", "journal", "overlay")) -> dict:
    from app.routers import chart, strategies as R
    out = {}
    if "list" in paths:
        full = await R.list_all()
        out["GET /api/strategies"] = {**full, "strategies": [s for s in full["strategies"]
                                                             if s["key"] in (MAIN, EDGE)]}
    if "detail" in paths:
        for key in (MAIN, EDGE):
            out[f"GET /api/strategies/{key}"] = await R.detail(key)
    if "live" in paths:
        full = await R.live_positions(None)
        out["GET /api/strategies/live-positions"] = {**full, "strategies": {
            k: v for k, v in full["strategies"].items() if k in (MAIN, EDGE)}}
    if "journal" in paths:
        from app.services import journal as J
        out["GET journal day"] = await J.get_day_detail(DAY)
        out["GET journal calendar"] = await J.get_calendar(DAY, DAY)
    if "overlay" in paths:
        chart._cache.clear()
        out["GET chart strategy-overlay?symbol=QQQ"] = await chart.overlay("QQQ")
    return out


async def _day(folder, script, **kw) -> dict:
    with pytest.MonkeyPatch.context() as m:
        folder.mkdir()
        from app.engine import entry_block
        from app.strategies.qqq_credit_spread import hand_closes
        for memory in (entry_block._blocked, entry_block._numbers, hand_closes._seen, hand_closes._alerted):
            memory.clear()                       # each day as in a new process: no Pause left over
        two = await two_day(m, folder, **kw)
        from app.broker import account_mode, status
        from app.routers import strategies as R
        from app.services import fund_allocation, market, strategy_positions as SP
        from app.strategies.qqq_credit_spread import strategy as main_strategy
        from app.strategies.qqq_range_edge import strategy as edge_strategy
        pinned = _pinned(two.clock)
        for module in (SP, R, main_strategy, fund_allocation, market):
            if hasattr(module, "datetime"):
                m.setattr(module, "datetime", pinned)
        m.setattr(edge_strategy, "NOT_READY", ())
        m.setattr(account_mode, "strategy_cap", lambda key: 1)
        m.setattr(fund_allocation, "_known", None)
        await fund_allocation.save_percents({MAIN: 50.0, EDGE: 50.0, "xsp_iron_fly": 0.0})
        m.setattr(status, "is_ready_cached", lambda: True)
        real = type(two.alpaca)._answer

        def answer(self, req):
            if (req.method, req.url.path) == ("GET", "/v2/account"):
                import httpx
                return httpx.Response(200, json={"equity": "5000", "last_equity": "5000", "status": "ACTIVE",
                                                 "options_buying_power": "4000", "buying_power": "4000"})
            return real(self, req)
        m.setattr(type(two.alpaca), "_answer", answer)

        async def marks(symbols):
            mids = {}
            for key, (s, l) in LEGS.items():
                mids.update({s: 0.42 if key == MAIN else 0.16, l: 0.21 if key == MAIN else 0.09})
            return {x: mids[x] for x in symbols if x in mids}

        async def spot(_root):
            return 651.20
        m.setattr(SP, "_marks", marks)
        m.setattr(SP, "_spot", spot)

        def show_running():
            engine_manager._tasks.clear()
            engine_manager._tasks.update({WHO[w]: t for w, t in two.clock.tasks.items()})
        try:
            return await script(two, show_running)
        finally:
            engine_manager._tasks.clear()
            await two.stop()
            assert two.alpaca.problems == [], two.alpaca.problems


async def test_make(tmp_path):
    out = {"_note": "Real answers of the server code in a test, range-edge taken as switched on. Made up: "
                    "the day, clock, prices, equity 5000, cap 1 and share 50% for each. Journal logs left out."}

    def at(hh, mm, start=None):
        async def script(two, show):
            two.start(*(start or ()))
            await two.until(hh, mm)
            show()
            return await _answers(two)
        return script
    out["both holding, 12:00"] = await _day(tmp_path / "a", at(12, 0))
    out["range-edge moved out, both holding, 12:00"] = await _day(tmp_path / "b", at(12, 0), first_price=650.10)
    out["only main trades, range-edge off, 12:00"] = await _day(tmp_path / "c", at(12, 0), who=("main",))
    out["only range-edge trades, main off, 12:00"] = await _day(tmp_path / "d", at(12, 0), who=("edge",))
    out["range-edge's entry in progress, main holding, 10:33"] = await _day(
        tmp_path / "e", at(10, 33), edge=("rest",))

    async def settled(two, show):
        two.start()
        await two.until(16, 10)
        show()
        evening = await _answers(two)
        two.alpaca.expire_spread("main", "worthless")
        two.alpaca.expire_spread("edge", "worthless")
        await two.next_morning()
        return {"after the close, 16:10, not settled yet": evening, "the next morning, settled": await _answers(two)}
    out.update(await _day(tmp_path / "f", settled))

    async def pause(two, show):
        from app.routers import strategies as R
        two.start()
        await two.until(12, 0)
        show()
        answer = await R.stop(EDGE)
        two.paused.add("edge")
        return {"POST /api/strategies/qqq_range_edge/stop": answer, "after it": await _answers(two, ("list", "detail"))}
    out["Pause pressed on range-edge while both hold, 12:00"] = await _day(tmp_path / "g", pause)

    async def pause_early(two, show):
        from app.routers import strategies as R
        two.start()
        await two.until(10, 0)
        show()
        return {"POST /api/strategies/qqq_range_edge/stop": await R.stop(EDGE),
                "after it": await _answers(two, ("list",))}
    out["Pause pressed on range-edge before any entry, 10:00"] = await _day(tmp_path / "h", pause_early)

    def short_gone(whose):
        async def script(two, show):
            from app.strategies.qqq_credit_spread import expiry
            from tests.test_qqq_closed_at_alpaca import by_hand
            two.start()
            await two.until(15, 46)
            oid = by_hand(two, (LEGS[EDGE][0], "buy", 0.16))[0]
            if whose == "Alpaca":
                two.alpaca.orders[oid].update(origin="broker", broker_reason="options_expiration")
            await expiry.reconcile_pending_qqq_expiries(now=two.clock.now(timezone.utc))
            show()
            during = await _answers(two)
            await two.until(16, 10)
            show()
            return {"15:46": during, "16:10, after the close": await _answers(two)}
        return script
    out["both held, then range-edge's sold option was bought back by hand"] = await _day(
        tmp_path / "i", short_gone("the user"))
    out["both held, then range-edge's sold option was closed by Alpaca"] = await _day(
        tmp_path / "j", short_gone("Alpaca"))

    def by_hand_at_two(who, part=False):
        async def script(two, show):
            from app.strategies.qqq_credit_spread import expiry
            from tests.test_qqq_closed_at_alpaca import by_hand
            (short, long), px = LEGS[WHO[who]], ((0.50, 0.20) if who == "main" else (0.12, 0.05))
            two.start()
            await two.until(14, 0)
            by_hand(two, *[(short, "buy", px[0]), (long, "sell", px[1])][:1 if part else 2])
            await expiry.reconcile_pending_qqq_expiries(now=two.clock.now(timezone.utc))
            show()
            during = await _answers(two)
            if not part:
                return {"14:00, booked": during}
            await two.until(16, 10)
            show()
            return {"14:00, noticed": during, "16:10, not booked": await _answers(two)}
        return script
    for n, who in enumerate(("edge", "main")):
        name = {"edge": "range-edge", "main": "main"}[who]
        out[f"both held, then {name} closed whole at Alpaca by hand"] = await _day(
            tmp_path / f"k{n}", by_hand_at_two(who))
        out[f"both held, then only {name}'s sold option bought back by hand"] = await _day(
            tmp_path / f"l{n}", by_hand_at_two(who, part=True))

    async def pin(two, show):
        two.start()
        await two.until(15, 0)
        from tests.test_qqq_closed_at_alpaca_both import ends_at
        ends_at(two, "edge", 647.5)
        await two.until(16, 10)
        show()
        return await _answers(two)
    out["range-edge ends as a pin, main worthless, 16:10: range-edge's result unknown"] = await _day(
        tmp_path / "m", pin)

    def clean(x):
        if isinstance(x, dict):
            return {k: ([] if k == "logs" else clean(v)) for k, v in x.items()}
        return [clean(v) for v in x] if isinstance(x, (list, tuple)) else x
    with open(os.environ["OUT"], "w") as f:
        json.dump(clean(out), f, indent=1, default=str)
