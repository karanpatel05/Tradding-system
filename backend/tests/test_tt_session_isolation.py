"""ADR-0009: each process keeps its own Tastytrade session in memory. Building it writes no
file, so no shared session store can let one process disturb another's session. (The dead
persist_session / session_store_path settings are pinned gone in test_settings_file.py.)"""
from __future__ import annotations

import types
from pathlib import Path

import pytest

from app.tastytrade import session as tt


def _files(*roots):
    return {p for root in roots for p in root.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts}


@pytest.mark.asyncio
async def test_building_the_session_is_process_local_and_writes_no_file(tmp_path, monkeypatch):
    fake = types.SimpleNamespace(tt_provider_secret="test-secret", tt_refresh_token="test-refresh")
    monkeypatch.setattr(tt, "get_settings", lambda: fake)
    monkeypatch.chdir(tmp_path)
    backend = tt.__file__.rsplit("/app/", 1)[0]
    before = _files(tmp_path, Path(backend) / "app")
    tt.reset_tt_session()
    try:
        first = await tt.get_tt_session()
        second = await tt.get_tt_session()
        assert first is not None and first is second          # one per process, cached
        assert _files(tmp_path, Path(backend) / "app") == before  # nothing written
        assert not list(Path(backend).glob(".session_store*"))
    finally:
        s = tt._session
        tt.reset_tt_session()
        if s is not None:
            await s._client.aclose()
