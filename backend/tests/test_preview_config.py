"""The tracked preview config (.claude/launch.json) can never trade or touch trading.db.

2026-12-02/03: a Claude-app preview of the "backend" config ran from the main checkout
with the real backend/.env and trading.db next to the live service. It placed its own
QQQ order on the shared paper account and overwrote the live session row (#42). The
preview now overrides the database, order routing and Alpaca keys on its command line.

The app still reads backend/.env for every setting the command line doesn't override,
so these tests build the app's real Settings from the preview's environment on top of
a .env full of live-looking values, and check that nothing that can trade survives."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import Settings

REPO = Path(__file__).resolve().parents[2]
LAUNCH = REPO / ".claude" / "launch.json"

# Every variable that decides whether the preview can trade or which DB it writes.
GUARDED = ("DATABASE_URL", "ENABLE_LIVE_ORDERS", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY")

LIVE_LOOKING_ENV = """\
APCA_API_KEY_ID=PKLIVELOOKINGKEY000
APCA_API_SECRET_KEY=livelookingsecret000
APCA_API_BASE_URL=https://paper-api.alpaca.markets
ENABLE_LIVE_ORDERS=true
DATABASE_URL=sqlite+aiosqlite:///{repo}/backend/trading.db
"""


def _backend_preview() -> dict:
    configs = json.loads(LAUNCH.read_text())["configurations"]
    (cfg,) = [c for c in configs if c.get("name") == "backend"]
    return cfg


def _preview_env() -> dict[str, str]:
    """KEY=VALUE arguments given to /usr/bin/env before the command."""
    cfg = _backend_preview()
    assert cfg["runtimeExecutable"] == "/usr/bin/env", (
        "the backend preview no longer sets its environment through /usr/bin/env; "
        "update this test so it still reads the preview's overrides")
    env = {}
    for arg in cfg["runtimeArgs"]:
        key, sep, value = arg.partition("=")
        if not sep or not key.isidentifier():
            break                                   # the command itself starts here
        env[key] = value
    return env


def test_the_preview_config_is_tracked_and_has_a_backend_entry():
    assert LAUNCH.is_file()
    assert _backend_preview()["port"] != 8765       # never the live service's port


def test_the_preview_overrides_every_guarded_setting_on_its_command_line():
    env = _preview_env()
    missing = [k for k in GUARDED if k not in env]
    assert not missing, f"preview does not override {missing}: backend/.env would supply them"
    assert env["APCA_API_KEY_ID"] == "" and env["APCA_API_SECRET_KEY"] == ""
    assert env["ENABLE_LIVE_ORDERS"].strip().lower() in ("false", "0", "no", "off")


def test_the_preview_database_is_a_scratch_file_never_trading_db():
    url = _preview_env()["DATABASE_URL"]
    assert url.startswith("sqlite"), url            # a local scratch file, not a server
    path = url.split(":///", 1)[1]
    assert Path(path).name != "trading.db" and "trading.db" not in url, url
    # A relative path resolves against the repo root (the preview's working directory).
    resolved = (REPO / path).resolve() if not Path(path).is_absolute() else Path(path)
    assert resolved != (REPO / "backend" / "trading.db").resolve()
    assert resolved.suffix == ".db"                 # git-ignored (*.db)


def test_settings_built_from_the_preview_env_cannot_trade_even_with_a_live_env_file(
        tmp_path, monkeypatch):
    env_file = tmp_path / "live-looking.env"
    env_file.write_text(LIVE_LOOKING_ENV.format(repo=REPO))
    for key in GUARDED:                             # drop the test suite's own safe values
        monkeypatch.delenv(key, raising=False)
    for key, value in _preview_env().items():
        monkeypatch.setenv(key, value)
    s = Settings(_env_file=str(env_file))
    assert s.apca_api_key_id == "" and s.apca_api_secret_key == ""
    assert s.enable_live_orders is False
    assert "trading.db" not in s.database_url


@pytest.mark.parametrize("dropped", GUARDED)
def test_without_the_override_the_live_env_file_would_win(tmp_path, monkeypatch, dropped):
    """Guards the guard: with one override removed, the .env value does come through."""
    env_file = tmp_path / "live-looking.env"
    env_file.write_text(LIVE_LOOKING_ENV.format(repo=REPO))
    for key in GUARDED:
        monkeypatch.delenv(key, raising=False)
    for key, value in _preview_env().items():
        if key != dropped:
            monkeypatch.setenv(key, value)
    s = Settings(_env_file=str(env_file))
    leaked = {"DATABASE_URL": "trading.db" in s.database_url,
              "ENABLE_LIVE_ORDERS": s.enable_live_orders is True,
              "APCA_API_KEY_ID": s.apca_api_key_id == "PKLIVELOOKINGKEY000",
              "APCA_API_SECRET_KEY": s.apca_api_secret_key == "livelookingsecret000"}
    assert leaked[dropped]


def test_the_preview_is_never_the_live_service():
    """ADR-0008: only the live launcher sets TS_LIVE_SERVICE; a preview must never save
    settings."""
    assert "TS_LIVE_SERVICE" not in _preview_env()


def test_the_preview_loads_its_own_settings_file(monkeypatch, tmp_path):
    """ADR-0008: the preview's APP_ENV_FILE is backend/.env.preview, never the live
    backend/.env, and nothing live-looking loads from its environment."""
    env = _preview_env()
    if "APP_ENV_FILE" not in env:
        pytest.xfail("waiting for SYSTEM MAINTAINENCE's launch.json change (ADR-0008 step 3)")
    from app import settings_file
    monkeypatch.setenv("APP_ENV_FILE", env["APP_ENV_FILE"])
    path = settings_file.env_path()
    assert path == settings_file.BACKEND_DIR / ".env.preview"
