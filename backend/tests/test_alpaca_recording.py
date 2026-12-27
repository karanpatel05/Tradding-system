"""The recorder itself (tests/alpaca_recording.py): what it hides, and what it must not."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from pathlib import Path

import httpx
import pytest

from app.broker import alpaca_client as ac
from app.config import get_settings
from tests import alpaca_recording
from tests.alpaca_recording import SAVE_ENV, Recorder


# These tests send orders (to a stand-in), so the test process is armed (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")
KEYS = ("PK-secret", "sk-secret")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch, tmp_path):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", KEYS[0])
    monkeypatch.setattr(s, "apca_api_secret_key", KEYS[1])
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(alpaca_recording, "FOLDER", tmp_path)
    monkeypatch.delenv(SAVE_ENV, raising=False)
    monkeypatch.delenv("CI", raising=False)


def _recorder(monkeypatch, ids="ab") -> Recorder:
    """A stand-in that gives the orders it receives these ids, in turn."""
    left = iter(ids)

    async def alpaca(req):
        if req.method == "POST":
            return httpx.Response(200, json={"id": f"id-{next(left)}"})
        return httpx.Response(200, json={})
    rec = Recorder(alpaca, KEYS)
    rec.install(monkeypatch)
    return rec


async def _post(ref, **body):
    return await ac.request("POST", "/v2/orders", json={"client_order_id": ref, **body})


async def _day(monkeypatch, ids, refs, cancel=0, **body) -> str:
    rec = _recorder(monkeypatch, ids)
    sent = [await _post(f"tsys-x-XSP-{r}", **body) for r in refs]
    await ac.request("DELETE", f"/v2/orders/{sent[cancel]['id']}")
    return rec.render("day")


@pytest.mark.asyncio
async def test_new_ids_and_refs_give_the_same_file_and_no_key_is_saved(monkeypatch):
    one = await _day(monkeypatch, "ab", ["0" * 8, "1" * 8])
    assert one == await _day(monkeypatch, "yz", ["9" * 8, "8" * 8])
    assert "secret" not in one and "tsys-x-XSP-<ref-2>" in one
    assert '"/v2/orders/<order-1>"' in one


@pytest.mark.asyncio
async def test_a_request_for_the_wrong_order_shows(monkeypatch):
    refs = ["0" * 8, "1" * 8]
    assert await _day(monkeypatch, "ab", refs) != await _day(monkeypatch, "ab", refs, cancel=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", [("1.20", "1.2"), ("1", 1), ("2026-11-23T14:45:00Z",
                                                             "2026-11-23T14:45:01Z")])
async def test_any_other_change_shows(monkeypatch, a, b):
    refs = ["0" * 8]
    assert await _day(monkeypatch, "a", refs, x=a) != await _day(monkeypatch, "a", refs, x=b)


@pytest.mark.asyncio
async def test_calls_side_by_side_are_written_the_same_whatever_their_timing(monkeypatch):
    class Orders:
        @staticmethod
        async def close(leg, turns):
            for i in range(2):
                for _ in range(turns):
                    await asyncio.sleep(0)
                await _post(f"tsys-{leg}-{i}{'0' * 7}", leg=leg, i=i)

    async def day(*turns):
        rec = _recorder(monkeypatch, "abcd")
        with monkeypatch.context() as m:
            rec.lanes(m, Orders, "close")
            await asyncio.gather(*(Orders.close(l, n) for l, n in zip("CP", turns)))
        return [e["lane"] for e in rec.entries if "lane" in e], rec.render("day")
    (sent_one, one), (sent_two, two) = await day(1, 9), await day(9, 1)
    assert sent_one != sent_two and one == two
    rows = [json.loads(x) for x in one.splitlines()[1:]]
    assert rows[0] == {"group": 1, "calls": ["C", "P"]} and rows[-1] == {"group_end": 1}
    bodies = [r["body"] for r in rows[1:-1]]
    assert [(b["leg"], b["i"]) for b in bodies] == [("C", 0), ("C", 1), ("P", 0), ("P", 1)]


@pytest.mark.asyncio
async def test_one_group_after_another_keeps_its_order(monkeypatch):
    """Kill buys the shorts back, then sells the longs: the reverse must not look the same."""
    class Orders:
        @staticmethod
        async def close(leg):
            await asyncio.sleep(0)                  # as a quote lookup does
            await _post(f"tsys-{leg}-00000000", leg=leg)

    async def day(*groups):
        rec = _recorder(monkeypatch, "abcd")
        with monkeypatch.context() as m:
            rec.lanes(m, Orders, "close")
            for g in groups:
                await asyncio.gather(*(Orders.close(l) for l in g))
        return rec.render("day")
    shorts_first = await day(["short C", "short P"], ["long C", "long P"])
    assert shorts_first == await day(["short P", "short C"], ["long P", "long C"])
    assert shorts_first != await day(["long C", "long P"], ["short C", "short P"])
    # Sent as one group: with these names the requests alone sort into the same order.
    p_first = await day(["1 short", "2 short"], ["3 long", "4 long"])
    merged = await day(["1 short", "2 short", "3 long", "4 long"])
    only = lambda s: [x for x in s.splitlines() if "method" in x]
    assert only(p_first) == only(merged) and p_first != merged


@pytest.mark.asyncio
async def test_a_different_number_of_polls_shows(monkeypatch):
    async def day(polls):
        rec = _recorder(monkeypatch, "a")
        await _post("tsys-x-00000000")
        for _ in range(polls):
            await ac.request("GET", "/v2/orders/id-a")
        return rec.render("day")
    assert '"repeat": 50' in await day(50)
    assert await day(50) != await day(51)


@pytest.mark.asyncio
async def test_check_needs_a_saved_file_saves_only_when_asked_and_never_in_ci(monkeypatch):
    rec = _recorder(monkeypatch)
    await _post("tsys-x-00000000", qty="1")
    with pytest.raises(AssertionError, match="no saved requests"):
        rec.check("day")
    monkeypatch.setenv(SAVE_ENV, "1")
    monkeypatch.setenv("CI", "true")
    with pytest.raises(AssertionError, match="CI"):
        rec.check("day")
    monkeypatch.delenv("CI")
    rec.check("day")
    monkeypatch.delenv(SAVE_ENV)
    rec.check("day")
    await _post("tsys-x-11111111", qty="2")
    with pytest.raises(AssertionError, match=r"changed at line 3(.|\n)*saved: \(nothing more\)"):
        rec.check("day")


@pytest.mark.asyncio
async def test_only_the_status_pages_own_read_is_left_out(monkeypatch):
    """The same path through any other client, or alpaca_client's, must be recorded."""
    from app.services import alpaca_status
    monkeypatch.setattr(alpaca_status, "_cache", {"value": None, "at": 0.0})
    rec = _recorder(monkeypatch)
    await alpaca_status.fetch_alpaca_status(force=True)
    assert rec.entries == []
    async with httpx.AsyncClient(headers=ac.headers()) as other:
        await other.get("https://paper-api.alpaca.markets/v2/account")
    await ac.request("GET", "/v2/account")
    direct, account = [json.loads(x) for x in rec.render("day").splitlines()[1:]]
    assert direct["path"] == account["path"] == "/v2/account"
    assert direct["client"] == "direct" and "client" not in account
    monkeypatch.setenv(SAVE_ENV, "1")
    rec.check("day")


@pytest.mark.asyncio
async def test_a_request_to_another_host_fails_the_check(monkeypatch):
    rec = _recorder(monkeypatch)
    for host in ("example.com", "alpaca.markets.example.com", "notalpaca.markets"):
        async with httpx.AsyncClient() as other:
            with contextlib.suppress(AssertionError):           # as the app might
                await other.get(f"https://{host}/v2/orders")
    assert len(rec.errors) == 3
    with pytest.raises(AssertionError, match="not Alpaca: example.com"):
        rec.check("day")


@pytest.mark.asyncio
@pytest.mark.parametrize("name,value", [("apca_api_key_id", "OTHER"),
                                        ("apca_api_secret_key", "OTHER")])
async def test_wrong_or_missing_key_headers_fail_the_check_and_are_never_shown(
        monkeypatch, name, value):
    rec = _recorder(monkeypatch)
    monkeypatch.setattr(get_settings(), name, value)
    with contextlib.suppress(AssertionError):
        await ac.request("GET", "/v2/positions")
    monkeypatch.setattr(ac, "headers", lambda: {})
    with contextlib.suppress(AssertionError):
        await ac.request("GET", "/v2/positions")
    assert len(rec.errors) == 2
    with pytest.raises(AssertionError, match="key headers") as err:
        rec.check("day")
    assert "secret" not in str(err.value) and "OTHER" not in str(err.value)


@pytest.mark.asyncio
async def test_a_longer_random_part_shows(monkeypatch):
    assert await _day(monkeypatch, "a", ["0" * 8]) != await _day(monkeypatch, "a", ["0" * 12])


@pytest.mark.asyncio
async def test_acting_on_the_wrong_order_of_someone_else_shows(monkeypatch):
    async def day(cancel):
        async def alpaca(req):
            return httpx.Response(200, json=[{"id": "x"}, {"id": "y"}]
                                  if req.url.path == "/v2/orders" else {})
        rec = Recorder(alpaca, KEYS)
        rec.install(monkeypatch)
        await ac.request("GET", "/v2/orders")
        await ac.request("DELETE", f"/v2/orders/{cancel}")
        return rec.render("day")
    assert "<other-order-1>" in await day("x") and "<other-order-2>" in await day("y")


def test_the_app_makes_no_web_request_the_recorder_cannot_see():
    """install() replaces httpx.AsyncClient on the module. A client imported by name, a
    synchronous one or another library would go round it. (backend/scripts may: they read
    market data and the calendar, and are no part of a trading day.)"""
    hidden = re.compile(r"from httpx import|import httpx as|httpx\.(Client|get|post|put|patch|delete|"
                        r"request|stream)\b|\b(import|from) (requests|aiohttp|urllib3|http\.client)\b|"
                        r"urllib\.request|urlopen")
    app = Path(__file__).parents[1] / "app"
    files = sorted(app.rglob("*.py"))
    assert len(files) > 100
    found = [f"{f.relative_to(app)}:{i}: {line.strip()}" for f in files
             for i, line in enumerate(f.read_text().splitlines(), 1) if hidden.search(line)]
    assert found == []


@pytest.mark.asyncio
async def test_a_request_whose_reply_is_lost_is_saved(monkeypatch):
    async def alpaca(req):
        raise httpx.ReadTimeout("lost", request=req)
    rec = Recorder(alpaca, KEYS)
    rec.install(monkeypatch)
    with pytest.raises(httpx.ReadTimeout):
        await _post("tsys-x-00000000", qty="1")
    assert '"qty": "1"' in rec.render("day")


@pytest.mark.asyncio
async def test_a_changed_tag_or_strategy_key_shows(monkeypatch):
    async def day(ref):
        rec = _recorder(monkeypatch, "a")
        await _post(ref)
        await ac.request("GET", "/v2/orders:by_client_order_id",
                         params={"client_order_id": ref})
        return rec.render("day")
    qqq = await day("tsys-qqq_credit_spread-QQQ-0a1b2c3d")
    assert qqq.count('"tsys-qqq_credit_spread-QQQ-<ref-1>"') == 2
    assert qqq == await day("tsys-qqq_credit_spread-QQQ-99999999")
    assert qqq != await day("tsys-xsp_iron_fly-QQQ-0a1b2c3d")
    assert qqq != await day("app-qqq_credit_spread-QQQ-0a1b2c3d")


@pytest.mark.asyncio
async def test_an_error_in_the_stand_in_fails_the_check_even_if_the_app_swallows_it(monkeypatch):
    async def alpaca(req):
        if req.method == "GET":
            raise AssertionError("unknown request")
        raise httpx.ReadTimeout("lost", request=req)
    rec = Recorder(alpaca, KEYS)
    rec.install(monkeypatch)
    monkeypatch.setenv(SAVE_ENV, "1")
    with pytest.raises(httpx.ReadTimeout):
        await _post("tsys-x-00000000")
    rec.check("day")                                    # a lost reply is part of a day
    try:
        await ac.request("GET", "/v2/clock")
    except Exception:  # noqa: BLE001 - as the app does
        pass
    with pytest.raises(AssertionError, match="GET /v2/clock.*unknown request"):
        rec.check("day")                                # not saved either
