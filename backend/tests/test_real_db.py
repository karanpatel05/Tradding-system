"""The tests and the research replay refuse both real databases, however they are spelled."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.real_db import real_database

BACKEND = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["trading.db", "trading-live.db"])
@pytest.mark.parametrize("url", [
    "sqlite+aiosqlite:///./{}", "sqlite:////srv/app/backend/{}", "sqlite:///../backend//{}",
    "sqlite:///./{}?mode=ro", "sqlite:///file:{}?uri=true"])
def test_both_real_databases_are_recognised(url, name):
    assert real_database(url.format(name)) == name
    assert real_database(url.format(name.upper())) == name
    assert real_database(url.format(name.replace(".", "%2E"))) == name


@pytest.mark.parametrize("name", ["trading.db", "trading-live.db"])
def test_a_link_with_another_name_is_recognised(tmp_path, name):
    (tmp_path / "scratch.db").symlink_to(tmp_path / name)
    assert real_database(f"sqlite:///{tmp_path}/scratch.db") == name


def test_a_scratch_database_is_fine(tmp_path):
    for url in ("", "sqlite+aiosqlite:///./_t_x.db", f"sqlite+aiosqlite:///{tmp_path}/s.db",
                "sqlite+aiosqlite:///:memory:"):
        assert real_database(url) is None


@pytest.mark.parametrize("name", ["trading.db", "trading-live.db", "Trading-Live.db"])
def test_the_test_package_refuses_to_load(tmp_path, name):
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/{name}"}
    out = subprocess.run([sys.executable, "-c", "import tests"], cwd=BACKEND, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and f"against {name.lower()}" in out.stderr
    assert not list(tmp_path.iterdir())
