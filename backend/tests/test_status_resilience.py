"""Connection status on databases created with the retired global trading flag."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import routes
from app.db import base
from app.db.models import SystemFlag


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
async def test_connection_status_ignores_retired_flag(tmp_path, monkeypatch, ready):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/legacy.db")
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        await base.init_db()
        async with base.session_scope() as db:
            db.add(SystemFlag(key="safe_mode", on=True, reason="historical mismatch"))

        monkeypatch.setattr(routes, "probe", AsyncMock(return_value="ok" if ready else "feed unavailable"))
        monkeypatch.setattr(routes, "is_ready_cached", lambda: ready)
        status = await routes._status()
        assert status.connected == ready
        assert status.conn_state == ("ready" if ready else "disconnected")
        assert status.safe_mode is False and status.safe_mode_reason is None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
