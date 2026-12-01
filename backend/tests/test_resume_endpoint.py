"""Older clients can request an on-demand reconciliation and see whether it succeeded."""
from unittest.mock import AsyncMock

import httpx
import pytest

from app import main
from app.engine import recovery
from app.routers import system
from app.services import alerts


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [True, False, RuntimeError("broker lookup failed")])
async def test_resume_checks_broker_without_pausing_trading(monkeypatch, outcome):
    check = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
    notify = AsyncMock()
    monkeypatch.setattr(system, "run_recovery", check)
    monkeypatch.setattr(system, "send_alert", notify)
    monkeypatch.setattr(system, "probe", AsyncMock(return_value="ok"))
    monkeypatch.setattr(system, "is_ready_cached", lambda: True)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post("/api/system/resume")
    assert response.status_code == 200
    assert response.json() == {"conn_state": "ready", "reconciled": outcome is True,
                               "safe_mode": False, "safe_mode_reason": None}
    check.assert_awaited_once()
    if isinstance(outcome, Exception):
        assert notify.await_args.args[0] == "reconciliation_failed"


@pytest.mark.asyncio
async def test_startup_reports_recovery_error_and_continues(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(recovery, "run_recovery", AsyncMock(side_effect=RuntimeError("broker lookup failed")))
    monkeypatch.setattr(alerts, "send_alert", notify)
    await main._startup_recovery()
    assert notify.await_args.args[0] == "reconciliation_failed"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
