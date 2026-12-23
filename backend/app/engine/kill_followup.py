"""K1: after the kill switch's flatten, reconcile what a strategy left behind.

Same pattern as ADR-0017's ``dashboard._end_entry_waits`` (a per-strategy hook the kill
switch calls once kill_all returns), for row K1 of the QQQ recovery state machine
(docs/qqq-close-hardening-table.md). Its contract: a failing reconcile never fails the
kill (logged and journaled, never raised into the reply); it sends no new order (only
the strategy's own tagged close orders are cancel-confirmed or booked; only Kill
flattens); the second pass runs in the background and alerts at most once per kill.

The kill path (routers/dashboard.kill_switch) calls ``first_pass()`` right after
``flatten_all`` and the QQQ share bookings, and before the ledger rows are closed. Each
strategy with an ``after_kill_reconcile()`` hook (today: the QQQ credit spread, PR B /
#188) resolves its own close orders (a working one is cancel-confirmed, a filled one booked
at its own fill) and returns what it could not resolve, as plain text. It runs every day,
hold on or off.

* **The first pass** runs inline, each hook with a timeout. Its problems go into the kill
  reply (``followup``) and the journal, but raise **no alert**: the flatten's own market
  close may still be filling, and the hook would report "still holds".
* **A second pass**, about 60 s later and once only, runs the hooks again. Anything still
  unresolved there, or a hook that crashes or times out in either pass, is **alerted**.

Never raises into the kill switch; never sends a new order itself.
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger("trading.kill_followup")

HOOK_TIMEOUT = 20.0          # seconds per strategy per pass
SECOND_PASS_DELAY = 60.0     # seconds after the first pass
_second: asyncio.Task | None = None
_sleep = asyncio.sleep       # the second pass's wait (a test hook)


def _hooks() -> list:
    from app.strategies.registry import list_strategies
    return [s for s in list_strategies() if callable(getattr(s, "after_kill_reconcile", None))]


async def _run_pass() -> tuple[dict[str, list[str]], dict[str, str]]:
    """(problems by strategy, failures by strategy): a failure is a crash or a timeout."""
    problems: dict[str, list[str]] = {}
    failures: dict[str, str] = {}
    for strat in _hooks():
        try:
            found = await asyncio.wait_for(strat.after_kill_reconcile(), timeout=HOOK_TIMEOUT)
        except asyncio.TimeoutError:
            failures[strat.key] = f"the check timed out after {HOOK_TIMEOUT:.0f} s"
            logger.error("Kill follow-up for %s timed out", strat.key)
            continue
        except Exception as exc:  # noqa: BLE001 - one strategy must not block the others
            failures[strat.key] = f"the check failed ({type(exc).__name__})"
            logger.exception("Kill follow-up for %s failed", strat.key)
            continue
        found = [str(p) for p in (found or []) if p]
        if found:
            problems[strat.key] = found
    return problems, failures


def _lines(problems: dict[str, list[str]], failures: dict[str, str]) -> list[str]:
    out = [f"{key}: {p}" for key, ps in problems.items() for p in ps]
    out += [f"{key}: {why}" for key, why in failures.items()]
    return out


async def _journal(message: str, level: str, data: dict) -> None:
    try:
        from app.services.journal import log_event
        await log_event(message, category="system", level=level, data=data)
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up journal write failed")


async def _alert(message: str, data: dict) -> None:
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert("kill_followup", message, data), timeout=10)
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up alert failed")


async def first_pass(*, second_pass: bool = True) -> list[str]:
    """Run the hooks now; returns the lines for the kill reply ([] = clean). Schedules the
    one second pass. A crash or timeout is alerted at once (it won't fix itself)."""
    try:
        problems, failures = await _run_pass()
    except Exception:  # noqa: BLE001 - the kill switch must never fail here
        logger.exception("Kill follow-up could not run")
        problems, failures = {}, {"kill_followup": "the follow-up could not run"}
    lines = _lines(problems, failures)
    if lines:
        await _journal("Kill follow-up (first pass, re-checked in about a minute): "
                       + "; ".join(lines), "warning",
                       {"problems": problems, "failures": failures, "pass": 1})
    if failures:
        await _alert("Kill switch follow-up could not check: "
                     + "; ".join(_lines({}, failures)), {"failures": failures, "pass": 1})
    if second_pass:
        schedule_second_pass()
    return lines


async def second_pass(delay: float | None = None) -> list[str]:
    """The one re-check after the delay: anything still unresolved is alerted."""
    await _sleep(SECOND_PASS_DELAY if delay is None else delay)
    try:
        problems, failures = await _run_pass()
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up (second pass) could not run")
        problems, failures = {}, {"kill_followup": "the follow-up could not run"}
    lines = _lines(problems, failures)
    if lines:
        message = ("After the kill switch, still unresolved a minute later: "
                   + "; ".join(lines) + ". Check the positions and orders at the broker.")
        await _journal(message, "error", {"problems": problems, "failures": failures,
                                          "pass": 2})
        await _alert(message, {"problems": problems, "failures": failures, "pass": 2})
    else:
        await _journal("Kill follow-up: everything reconciled a minute after the kill",
                       "info", {"pass": 2})
    return lines


def schedule_second_pass() -> None:
    """One pending second pass at a time: a new kill restarts the minute."""
    global _second
    if _second is not None and not _second.done():
        _second.cancel()
    try:
        _second = asyncio.get_running_loop().create_task(second_pass())
    except RuntimeError:
        _second = None


def reset_state() -> None:
    """Tests."""
    global _second
    if _second is not None and not _second.done():
        _second.cancel()
    _second = None
