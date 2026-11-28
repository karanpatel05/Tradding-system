"""PUT /auth/tastytrade persists creds to the .env file, updates live settings, and
resets the cached TT session; GET reports configured-ness without echoing secrets."""
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.auth import routes as auth_routes
from app.broker import status as broker_status
from app.config import get_settings
from app.main import app


def test_put_persists_and_get_masks(tmp_path, monkeypatch):
    envfile = tmp_path / ".env"
    monkeypatch.setattr(auth_routes, "_ENV_PATH", envfile)
    reset_calls = []
    monkeypatch.setattr(auth_routes, "reset_tt_session", lambda: reset_calls.append(1))
    monkeypatch.setattr(get_settings(), "tt_provider_secret", "")
    monkeypatch.setattr(get_settings(), "tt_refresh_token", "")
    probe = AsyncMock(return_value="ok")
    monkeypatch.setattr(auth_routes, "probe", probe)
    monkeypatch.setattr(broker_status, "probe", probe)

    client = TestClient(app)
    url = "/api/auth/tastytrade"
    response = client.put(url, json={"provider_secret": "sek", "refresh_token": "reftok"})
    assert response.status_code == 200
    out = response.json()
    assert out["configured"] is True and out["has_secret"] and out["has_refresh"]
    assert "sek" not in str(out) and "reftok" not in str(out)
    text = envfile.read_text()
    assert "TT_PROVIDER_SECRET=sek" in text and "TT_REFRESH_TOKEN=reftok" in text
    assert get_settings().tt_provider_secret == "sek"
    assert reset_calls, "session cache must be reset after creds change"

    # upsert (not append-duplicate) on second save
    assert client.put(url, json={"provider_secret": "sek2"}).status_code == 200
    text = envfile.read_text()
    assert text.count("TT_PROVIDER_SECRET=") == 1 and "sek2" in text
    assert "TT_REFRESH_TOKEN=reftok" in text          # untouched field kept

    status = client.get(url).json()
    assert status["configured"] is True
