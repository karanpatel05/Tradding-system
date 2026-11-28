"""Chart and dashboard requests can read market data without signing in."""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import dashboard


@pytest.mark.parametrize(("path", "provider"), [
    ("status", "get_market_status"),
    ("overview", "get_market_overview"),
    ("bars?symbol=SPY", "get_bars"),
    ("bars/preview?symbol=SPY", "preview_bars"),
    ("quotes?symbols=SPY", "get_quotes"),
    ("minutes?symbol=SPY", "saved_minutes"),
])
def test_market_data_reads_are_open(path, provider):
    data = {"symbol": "SPY"}
    with patch.object(dashboard, provider, autospec=True, return_value=data):
        response = TestClient(app).get(f"/api/market/{path}")
    assert response.status_code == 200
    assert response.json() == data
