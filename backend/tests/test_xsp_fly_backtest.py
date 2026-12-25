"""XSP fly historical replay feed (real trade prints) and an end-to-end replay day.

Run: DATABASE_URL=sqlite+aiosqlite:///./_t_xspbt.db ../.venv/bin/python -m pytest tests/test_xsp_fly_backtest.py
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.strategies.iron_fly.backtest import (BarSeries, SimClock, TradePrintFeed,
                                                  aggregate, path_price, replay)
from app.strategies.iron_fly.params import IronFlyParams

ET = ZoneInfo("America/New_York")
D = date(2026, 11, 23)


def ms(hh, mm):
    return int(datetime.combine(D, time(hh, mm), tzinfo=ET).timestamp() * 1000)


def bar(hh, mm, o, h, l, c):
    return {"time": ms(hh, mm), "open": o, "high": h, "low": l, "close": c}


def spot_bars(level=600.2, close=600.2):
    out = []
    t = datetime.combine(D, time(9, 30), tzinfo=ET)
    while t.time() < time(16, 0):
        last = t.time() == time(15, 55)
        out.append(bar(t.hour, t.minute, level, level + 0.3, level - 0.3,
                       close if last else level))
        t += timedelta(minutes=5)
    out.append(bar(16, 0, 1.0, 1.0, 1.0, 1.0))           # after-hours print: ignored
    return out


def test_path_walks_low_then_high_on_up_bar_and_high_then_low_on_down_bar():
    up = {"open": 10, "high": 13, "low": 9, "close": 12}
    assert [round(path_price(up, f), 4) for f in (0, 1 / 3, 2 / 3, 1)] == [10, 9, 13, 12]
    down = {"open": 10, "high": 11, "low": 7, "close": 8}
    assert [round(path_price(down, f), 4) for f in (0, 1 / 3, 2 / 3, 1)] == [10, 11, 7, 8]


def test_series_carries_last_print_forward_without_look_ahead():
    s = BarSeries([bar(9, 40, 2.0, 2.2, 1.9, 2.1), bar(10, 0, 3.0, 3.0, 3.0, 3.0)], 5)
    at = lambda hh, mm, ss=0: datetime.combine(D, time(hh, mm, ss), tzinfo=ET)  # noqa: E731
    assert s.price_at(at(9, 39)) is None                  # nothing printed yet
    assert s.price_at(at(9, 40)) == 2.0                   # bar open at its start
    assert s.price_at(at(9, 45)) == 2.1                   # carried close, not the 10:00 bar
    assert s.price_at(at(9, 59, 59)) == 2.1
    assert s.price_at(at(10, 0)) == 3.0


@pytest_asyncio.fixture(autouse=True)
async def _no_fly_sessions():
    """A replay creates the day's session row, so one left by another test (or by the
    replay before it) would make it skip the day. Start clean and leave nothing."""
    from sqlalchemy import delete

    from app.db.base import init_db, session_scope
    from app.db.models import IronFlySession

    async def clean():
        async with session_scope() as s:
            await s.execute(delete(IronFlySession)
                            .where(IronFlySession.strategy_key == "xsp_iron_fly"))
    await init_db()
    await clean()
    yield
    await clean()


def _day():
    legs = {}
    for r, k, px in (("C", 600, 2.5), ("P", 600, 2.3), ("C", 610, 0.3), ("P", 590, 0.4)):
        decay = [bar(9, 45, px, px, px, px), bar(15, 55, px * 0.1, px * 0.1, px * 0.1,
                                                   px * 0.1)]
        legs[f".XSP261123{r}{k}"] = {"right": r, "strike": k, "5m": decay, "1m": []}
    return {"date": D.isoformat(), "spot_945": 600.2, "body": 600.0, "contracts": legs}


@pytest.mark.asyncio
async def test_feed_lists_only_fetched_contracts_and_settles_at_1600_bar():
    clock = SimClock(datetime.combine(D, time(9, 45), tzinfo=ET))
    feed = TradePrintFeed(clock, BarSeries(spot_bars(close=601.0), 5), _day(), 5, 0.10)
    cs = await feed.contracts("XSP", D)
    assert sorted((c.right, c.strike) for c in cs) == [("C", 600.0), ("C", 610.0),
                                                       ("P", 590.0), ("P", 600.0)]
    q = feed.quote(".XSP261123C600")
    assert (q.bid, q.ask, q.ts) == (pytest.approx(2.45), pytest.approx(2.55), clock.now())
    close = datetime.combine(D, time(16, 0), tzinfo=ET)
    assert await feed.settlement_price("XSP", D, close, close - timedelta(seconds=1)) is None
    assert await feed.settlement_price("XSP", D, close, close) == 601.0


@pytest.mark.asyncio
async def test_replay_runs_the_live_runner_end_to_end():
    from app.db.base import init_db
    await init_db()
    rows = await replay([_day()], BarSeries(spot_bars(), 5), IronFlyParams(ticker="XSP", monitor_interval=5, entry_mid_tries=1,
                                              entry_reprice_step=0.05, max_entry_concession=0.10),
                        minutes=5, width=0.05)
    (r,) = rows
    assert r["status"] == "settled" and r["body"] == 600.0 and not r["stops"]
    assert r["net_credit"] == pytest.approx(2.5 + 2.3 - 0.3 - 0.4 - 4 * 0.025, abs=1e-6)
    gross = (r["net_credit"] - 0.2) * 100                # settles 600.2: call ITM 0.2
    assert r["pnl"] == pytest.approx(gross - 4.0, abs=0.02)
    agg = aggregate(rows)
    assert agg["traded"] == 1 and agg["no_stop_days"] == 1 and agg["data_gap_skips"] == {}
