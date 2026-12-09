"""Read-only Alpaca account activities: paged in full or not at all, and served by the
app without account identifiers."""
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from app.broker import activities
from app.broker import alpaca_client as ac
from app.config import get_settings


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)


def _row(i, kind="FEE"):
    return {"id": f"2026120{i:04d}::x", "activity_type": kind, "date": "2026-12-07",
            "net_amount": "-0.25", "account_id": "SECRET-ACCT", "symbol": "XSP"}


@pytest.mark.asyncio
async def test_pages_through_every_row_with_the_filters(monkeypatch):
    rows = [_row(i) for i in range(150)]
    seen = []

    def handler(req):
        assert req.method == "GET" and req.url.path == "/v2/account/activities"
        p = dict(req.url.params)
        seen.append(p)
        start = 0 if "page_token" not in p else next(
            i for i, r in enumerate(rows) if r["id"] == p["page_token"]) + 1
        return httpx.Response(200, json=rows[start:start + int(p["page_size"])])
    _mock(monkeypatch, handler)
    out = await activities.account_activities(("FILL", "FEE"), on=date(2026, 12, 8))
    assert len(out) == 150
    assert seen[0]["activity_types"] == "FILL,FEE" and seen[0]["date"] == "2026-12-08"
    assert seen[1]["page_token"] == rows[99]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"message": "nope"}, [{"activity_type": "FEE"}]])
async def test_a_bad_page_raises_instead_of_returning_part(monkeypatch, reply):
    _mock(monkeypatch, lambda req: httpx.Response(200, json=reply))
    with pytest.raises(activities.ActivitiesIncomplete):
        await activities.account_activities(on=date(2026, 12, 8))


@pytest.mark.asyncio
async def test_a_repeated_page_raises(monkeypatch):
    full = [_row(i) for i in range(activities.PAGE_SIZE)]
    _mock(monkeypatch, lambda req: httpx.Response(200, json=full))
    with pytest.raises(activities.ActivitiesIncomplete):
        await activities.account_activities(on=date(2026, 12, 8))


def test_the_endpoint_serves_rows_without_account_ids(monkeypatch):
    from app.main import app
    from app.routers import dashboard
    monkeypatch.setattr(dashboard, "alpaca_ready_cached", lambda: True)
    _mock(monkeypatch, lambda req: httpx.Response(200, json=[_row(1), _row(2, "FILL")]))
    client = TestClient(app)
    body = client.get("/api/account/activities?date=2026-12-08").json()
    assert body["date"] == "2026-12-08" and body["types"] == ["FILL", "FEE"]
    assert len(body["activities"]) == 2
    assert all("account_id" not in r for r in body["activities"])
    assert client.get("/api/account/activities?date=2026-12-08&types=FEE;DROP").status_code == 422
    assert client.post("/api/account/activities?date=2026-12-08").status_code == 405


def test_the_endpoint_reports_503_when_alpaca_is_unreadable(monkeypatch):
    from app.main import app
    from app.routers import dashboard
    monkeypatch.setattr(dashboard, "alpaca_ready_cached", lambda: True)
    _mock(monkeypatch, lambda req: httpx.Response(500, json={"message": "down"}))
    assert TestClient(app).get("/api/account/activities?date=2026-12-08").status_code == 503



def test_account_numbers_in_fee_descriptions_are_redacted():
    row = {"id": "x", "activity_type": "FEE", "activity_sub_type": "ORF",
           "description": "ORF fee for proceed of 258 contracts on 2026-12-07 by PA3XYZ123",
           "account_id": "SECRET"}
    out = activities.public(row)
    assert "PA3XYZ123" not in str(out) and "SECRET" not in str(out)
    assert out["description"].endswith("by <account>")
    assert activities.public({"id": "y", "description": "Index Contract Fee"})["description"] \
        == "Index Contract Fee"
