"""Which released version is this (ADR-0030)? Read-only, from what the live launcher exports:

* ``TS_RELEASE_RUNNING``   the commit the live checkout is on, 40 hex digits
* ``TS_RELEASE_RECORDED``  the commit the release record names, or empty
* ``TS_RELEASE_PROBLEM``   a fixed code from ``PROBLEMS``, or empty

``/api/system/status`` shows them as ``release``, and a problem is alerted once per start.
Nothing here is trusted as text: a value of another shape is dropped and reported as
"unknown", never echoed. Without the variables (previews, tests, an older launcher)
everything is null and nothing is alerted.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

logger = logging.getLogger("trading.release")

RUNNING, RECORDED, PROBLEM = "TS_RELEASE_RUNNING", "TS_RELEASE_RECORDED", "TS_RELEASE_PROBLEM"
PROBLEMS = {
    "record_missing": "there is no release record",
    "record_unusable": "the release record is damaged, or names a commit that isn't here",
    "commit_mismatch": "the running version is not the released one",
    "unknown": "the launcher reported something this version doesn't understand",
}
ALERT_TIMEOUT = 10.0
_COMMIT = re.compile(r"[0-9a-f]{40}")


def release() -> dict:
    """{"running", "recorded", "problem"}: full commit ids and a code, or null."""
    raw = {name: os.environ.get(name, "").strip() for name in (RUNNING, RECORDED, PROBLEM)}
    if not any(raw.values()):
        return {"running": None, "recorded": None, "problem": None}
    running, recorded = (raw[n] if _COMMIT.fullmatch(raw[n]) else None for n in (RUNNING, RECORDED))
    problem = raw[PROBLEM] or None
    if problem is not None and problem not in PROBLEMS:
        problem = "unknown"
    if problem is None:
        if running is None or recorded is None:
            problem = "unknown"               # half a report, or a value that isn't a commit
        elif running != recorded:
            problem = "commit_mismatch"
    return {"running": running, "recorded": recorded, "problem": problem}


async def alert_problem() -> None:
    """Once per start, whether this process trades or came up as a read-only observer: then
    it matters most. Never raises, never holds startup up for long."""
    r = release()
    if r["problem"] is None:
        return

    def short(commit: str | None) -> str:
        return commit[:7] if commit else "not known"
    message = (f"Release check: {PROBLEMS[r['problem']]}. Running {short(r['running'])}, released "
               f"{short(r['recorded'])}. This doesn't stop the app, but the version needs a look "
               f"before the next restart.")
    logger.error(message)
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert("release_problem", message, r), timeout=ALERT_TIMEOUT)
    except Exception:  # noqa: BLE001 - an alert must never stop startup
        logger.exception("Release alert failed")
