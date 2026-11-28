from datetime import datetime
import socket

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.routers.dashboard import router
from app.services import chart_data, minute_store
from app.services.market import ET


def stamp(day, clock):
    return int(datetime.fromisoformat(f"2026-11-{day}T{clock}").replace(tzinfo=ET).timestamp() * 1000)


def bar(day, clock, price):
    return {"time": stamp(day, clock), "open": price, "high": price + 3,
            "low": price - 1, "close": price + 1, "volume": 2.5}


@pytest_asyncio.fixture
async def client(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'preview.db'}")
    monkeypatch.setattr(minute_store, "engine", engine)
    monkeypatch.setattr(minute_store, "session_scope", async_sessionmaker(engine).begin)
    await minute_store.init_archive()

    def fail_network(*args, **kwargs):
        pytest.fail("An archive preview attempted to use the network or market feed")

    monkeypatch.setattr(socket.socket, "connect", fail_network)
    monkeypatch.setattr(chart_data, "facade_bars", fail_network)
    monkeypatch.setattr(chart_data, "facade_stock_quotes", fail_network)
    app = FastAPI()
    app.include_router(router)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield http
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_buckets_gaps_from_regular_open_and_observes_early_close(client):
    first = bar(27, "09:33", 100)
    second = bar(27, "09:35", 90)
    third = bar(27, "09:48", 120)
    fourth = bar(27, "10:10", 110)
    last = bar(27, "12:59", 105)
    await minute_store.save_minutes("SPY", [
        bar(19, "15:49", 80), bar(26, "10:00", 70), bar(27, "09:29", 80),
        first, second, third, fourth, last, bar(27, "13:00", 80),
    ])
    expected_times = {
        "1m": ["09:33", "09:35", "09:48", "10:10", "12:59"],
        "5m": ["09:30", "09:35", "09:45", "10:10", "12:55"],
        "15m": ["09:30", "09:45", "10:00", "12:45"],
        "30m": ["09:30", "10:00", "12:30"],
        "1h": ["09:30", "12:30"],
    }
    for interval, clocks in expected_times.items():
        response = await client.get("/api/market/bars/preview", params={"symbol": "spy", "interval": interval})
        assert response.status_code == 200
        body = response.json()
        assert (body["symbol"], body["source"], body["interval"]) == ("SPY", "archive", interval)
        assert [b["time"] for b in body["bars"]] == [stamp(27, clock) for clock in clocks]
        if interval == "1m":
            assert body["bars"] == [first, second, third, fourth, last]
        if interval == "1h":
            assert body["bars"] == [
                {"time": stamp(27, "09:30"), "open": 100, "high": 123, "low": 89, "close": 111, "volume": 10},
                {**last, "time": stamp(27, "12:30")},
            ]


@pytest.mark.asyncio
async def test_preview_limits_output_and_looks_past_premarket_only_day(client):
    opening = bar(25, "09:30", 100)
    minutes = [{**opening, "time": opening["time"] + i * 60_000} for i in range(390)]
    await minute_store.save_minutes("SPY", [*minutes, bar(27, "08:00", 99)])
    one = await client.get("/api/market/bars/preview", params={"symbol": "SPY", "interval": "1m"})
    assert one.json()["bars"] == minutes[-chart_data.PREVIEW_MAX_BARS:]
    await minute_store.save_minutes("SPY", [bar(27, "09:31", 102)])
    five = await client.get("/api/market/bars/preview", params={"symbol": "SPY"})
    candles = five.json()["bars"]
    assert len(candles) == 79
    assert [b["time"] for b in candles[-2:]] == [stamp(25, "15:55"), stamp(27, "09:30")]


@pytest.mark.asyncio
async def test_preview_missing_archive_and_invalid_input(client):
    response = await client.get("/api/market/bars/preview", params={"symbol": "NEW"})
    assert response.status_code == 200
    assert response.json()["bars"] == [] and response.json()["source"] is None
    for params in ({"symbol": "../bad"}, {"symbol": "SPY", "interval": "1d"}):
        assert (await client.get("/api/market/bars/preview", params=params)).status_code == 400
