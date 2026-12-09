"""The hosted stack's backtest refresher can refresh reports but can never trade or save settings.

docker-compose.yml runs the daily QQQ/SPY/XSP backtest refreshes in a "refresher" service
built from the backend image (deploy/backtest-refresher.sh). ADR-0008: only the live
service (the compose "backend") may carry TS_LIVE_SERVICE. These checks read the compose
file as text, so they need no YAML library and no Docker."""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COMPOSE = (REPO / "docker-compose.yml").read_text()
LOOP = REPO / "deploy" / "backtest-refresher.sh"


def _service(name: str) -> str:
    """The text of one top-level service block (2-space indented key under services:)."""
    m = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][\w-]*:\n|^\S|\Z)", COMPOSE, re.S | re.M)
    assert m, f"no {name!r} service in docker-compose.yml"
    return m.group(1)


def test_only_the_backend_is_the_live_service():
    assert "TS_LIVE_SERVICE" in _service("backend")
    assert "TS_LIVE_SERVICE" not in _service("refresher")
    assert COMPOSE.count("TS_LIVE_SERVICE:") == 1


def test_refresher_runs_the_loop_not_the_app():
    svc = _service("refresher")
    assert "/opt/refresher/backtest-refresher.sh" in svc
    assert "uvicorn" not in svc
    assert "postgres" not in svc                      # no DB dependency, no Postgres URL
    url = re.search(r"DATABASE_URL:\s*(\S+)", svc)
    assert url and "trading.db" not in url.group(1) and url.group(1).startswith("sqlite")


def test_refresher_reads_settings_read_only_and_shares_the_report_cache():
    svc, backend = _service("refresher"), _service("backend")
    assert "./backend/.env:/app/.env:ro" in svc
    assert "./backend/scripts:/app/scripts:ro" in svc
    assert "./backend/data_cache:/app/data_cache" in svc
    assert "./backend/data_cache:/app/data_cache" in backend   # the API serves what it writes


def test_backend_answers_the_refresher_by_its_compose_name():
    hosts = re.search(r"ALLOWED_HOSTS:\s*(\S+)", _service("backend")).group(1)
    assert "backend" in hosts.split(",")
    assert "XSP_APP_URL: http://backend:8000" in _service("refresher")


def test_loop_runs_each_refresh_scheduled_with_retries():
    text = LOOP.read_text()
    assert 'JOBS="${REFRESH_JOBS:-qqq spy xsp}"' in text
    assert "scripts.refresh_${name}_backtest\" --scheduled" in text
    assert "America/New_York" in text and "time(6, 15)" in text
    assert "TS_LIVE_SERVICE" not in text
