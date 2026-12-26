"""The recorder itself (tests/alpaca_recording.py): what it hides, and what it must not."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.broker import alpaca_client as ac
from app.config import get_settings
from tests import alpaca_recording
from tests.alpaca_recording import SAVE_ENV, Recorder


@pytest.fixture(autouse=True)
def _cfg(monkeypatch, tmp_path):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK-secret")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk-secret")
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
    rec = Recorder(alpaca)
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
        return [e["lane"] for e in rec.entries], rec.render("day")
    (sent_one, one), (sent_two, two) = await day(1, 9), await day(9, 1)
    assert sent_one != sent_two and one == two
    bodies = [json.loads(x)["body"] for x in one.splitlines()[1:]]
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
    """It shares its path with the app's balance read, which must be recorded; so must
    any new code that calls Alpaca with a client of its own."""
    from app.services import alpaca_status
    monkeypatch.setattr(alpaca_status, "_cache", {"value": None, "at": 0.0})
    rec = _recorder(monkeypatch)
    await alpaca_status.fetch_alpaca_status(force=True)
    async with httpx.AsyncClient(timeout=1) as other:
        assert (await other.get("https://example.com/v2/orders")).status_code == 503
        assert rec.entries == []
        await other.get("https://paper-api.alpaca.markets/v2/orders")
    await ac.request("GET", "/v2/account")
    direct, account = [json.loads(x) for x in rec.render("day").splitlines()[1:]]
    assert (direct["path"], direct["client"]) == ("/v2/orders", "direct")
    assert account["path"] == "/v2/account" and "client" not in account


@pytest.mark.asyncio
async def test_a_request_whose_reply_is_lost_is_saved(monkeypatch):
    async def alpaca(req):
        raise httpx.ReadTimeout("lost", request=req)
    rec = Recorder(alpaca)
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
    rec = Recorder(alpaca)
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
