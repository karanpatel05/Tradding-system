"""Settings must read backend/.env by absolute path: the LaunchAgent runs uvicorn from
the repo root, so a CWD-relative env_file silently reads the wrong file (saved Tastytrade
creds vanished on every restart until this was anchored). ADR-0008: the path comes from
app.settings_file.env_path() (the test run itself loads none: APP_ENV_FILE="")."""
from pathlib import Path

from app import settings_file
from app.config import _BASE_DIR


def test_env_file_is_absolute_and_in_backend(monkeypatch, tmp_path):
    monkeypatch.delenv("APP_ENV_FILE", raising=False)
    monkeypatch.chdir(tmp_path)                       # any working directory
    p = settings_file.env_path()
    assert p is not None and Path(p).is_absolute()
    assert p == _BASE_DIR / ".env"
    assert p.parent.name == "backend"
