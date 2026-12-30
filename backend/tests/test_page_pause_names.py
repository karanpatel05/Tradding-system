"""The Strategies page offers Pause even when it can't read the strategies list, from a fixed
list of names in the page. A new strategy without its line there would have no Pause then."""
from __future__ import annotations

import re
from pathlib import Path

from app.strategies.registry import list_strategies

PAGE = Path(__file__).resolve().parents[2] / "frontend/src/components/onepage/pauseRow.js"


def names_in(text: str) -> dict[str, str]:
    block = re.search(r"const NAMES = \{(.*?)\};", text, re.S)
    assert block, "pauseRow.js has no NAMES list any more: update this test with it"
    return dict(re.findall(r'(\w+): "([^"]+)"', block[1]))


def test_the_page_can_pause_every_strategy_without_the_list():
    app = {s.key: s.name for s in list_strategies()
           if s.ready and not s.archived and not s.external_runner}
    assert app, "the app has strategies"
    assert names_in(PAGE.read_text(encoding="utf-8")) == app
