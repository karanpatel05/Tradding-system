"""K1: after the kill switch's flatten, reconcile what a strategy left behind.

Same pattern as ADR-0017's ``dashboard._end_entry_waits`` (a per-strategy hook the kill
switch calls once kill_all returns), for row K1 of the QQQ recovery state machine
(docs/qqq-close-hardening-table.md). Each strategy with an ``after_kill_reconcile()`` hook
(today: the QQQ credit spread, #188) cancel-confirms its own tagged close orders still
working, books those that filled at their own fill, and returns what it could not resolve
as plain text. It never submits an order; only Kill flattens. Every day, hold on or off.

The contract (ARCHITECT, CODE REVIEWER on #189):

* **Never fails the kill.** Errors are logged and journaled; the reply always carries
  ``followup`` (the lines), never an exception.
* **One reconcile at a time.** A module lock serialises the passes, and a new kill first
  cancels a pending second pass, so two hooks never book the same session at once.
* **A hook is never cancelled mid-way** (it may be between a booking's two writes): each
  runs as its own task; a pass waits for it up to ``HOOK_TIMEOUT`` and then reports it
  "still running", and the next pass waits on the SAME task instead of starting another.
* **The first pass** runs inline (the strategies are already marked stopped). A line about
  a live order (a close still working or unknown: it could still fill) and a crash or
  timeout are alerted at once. Only the ledger's "still holds" lines wait, because the
  flatten's own market close may still be filling.
* **The second pass**, once, ``SECOND_PASS_DELAY`` later in the background (a new kill
  restarts it), alerts anything still unresolved. It skips a strategy started again in
  the meantime (running, or no longer "stopped"): it never touches a new day's orders.
  A restart in that minute loses it (the live-order lines were already alerted).
  It then closes the records of legs whose kill close filled meanwhile (``kill_records``,
  read-only at Alpaca; the five-minute expiry pass repeats that and survives a restart).
"""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger("trading.kill_followup")

HOOK_TIMEOUT = 20.0          # seconds a pass waits for one strategy's hook
SECOND_PASS_DELAY = 60.0     # seconds after the first pass
ALERT_TIMEOUT = 10.0         # seconds one alert send may take
QUIET_MARKER = "still holds"  # the ledger lines the first pass doesn't alert on
_second: asyncio.Task | None = None
_running: dict[str, asyncio.Task] = {}     # a hook task per strategy, reused across passes
_locks: dict[int, asyncio.Lock] = {}       # one per event loop (tests run several)
_bg: set[asyncio.Task] = set()             # alert sends (strong refs)
_at_kill: dict[str, str | None] = {}        # each hook strategy's status at the kill
SHUTDOWN_WAIT = 10.0                        # seconds shutdown waits for running hooks
_sleep = asyncio.sleep                      # the second pass's wait (a test hook)


def _hooks() -> list:
    from app.strategies.registry import list_strategies
    return [s for s in list_strategies() if callable(getattr(s, "after_kill_reconcile", None))]


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(id(loop))
    if lock is None:
        _locks.clear()               # an old loop's lock is useless now
        lock = _locks[id(loop)] = asyncio.Lock()
    return lock


async def _status(key: str) -> str | None:
    from app.db.base import session_scope
    from app.db.models import StrategyState
    async with session_scope() as session:
        st = await session.get(StrategyState, key)
        return None if st is None else st.status


async def _snapshot(keys: list[str]) -> None:
    """Each strategy's status right after the kill (stopped, or e.g. idle)."""
    _at_kill.clear()
    for key in keys:
        try:
            _at_kill[key] = await _status(key)
        except Exception:  # noqa: BLE001 - unknown: _restarted then skips it
            logger.exception("Kill follow-up: can't read %s's state at the kill", key)


async def _restarted(key: str) -> bool:
    """Started, paused or otherwise changed since the kill: the second pass leaves it
    alone. Compared with its status at the kill (an idle strategy stays idle)."""
    from app.engine.manager import engine_manager
    if engine_manager.is_running(key):
        return True
    if key not in _at_kill:
        return True                     # no snapshot: don't touch it
    try:
        return await _status(key) != _at_kill[key]
    except Exception:  # noqa: BLE001 - unknown: don't touch it
        logger.exception("Kill follow-up: can't read %s's state; skipping it", key)
        return True


def _hook_task(strat) -> asyncio.Task:
    task = _running.get(strat.key)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.get_running_loop().create_task(strat.after_kill_reconcile())
        _running[strat.key] = task
    return task


async def _run_pass(*, skip_restarted: bool) -> tuple[dict[str, list[str]], dict[str, str]]:
    """(problems by strategy, failures by strategy). One pass at a time."""
    problems: dict[str, list[str]] = {}
    failures: dict[str, str] = {}
    async with _lock():
        for strat in _hooks():
            if skip_restarted and await _restarted(strat.key):
                logger.info("Kill follow-up: %s was started again; not re-checked", strat.key)
                continue
            task = _hook_task(strat)
            done, _ = await asyncio.wait({task}, timeout=HOOK_TIMEOUT)
            if not done:            # never cancelled: it may be mid-booking
                failures[strat.key] = (f"the check is still running after "
                                       f"{HOOK_TIMEOUT:.0f} s")
                logger.error("Kill follow-up for %s still running", strat.key)
                continue
            if task.cancelled():
                failures[strat.key] = "the check was cancelled"
                continue
            exc = task.exception()
            if exc is not None:
                failures[strat.key] = f"the check failed ({type(exc).__name__})"
                logger.error("Kill follow-up for %s failed", strat.key, exc_info=exc)
                continue
            found = [str(p) for p in (task.result() or []) if p]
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


async def _send_alert(message: str, data: dict, kind: str = "kill_followup") -> None:
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert(kind, message, data),
                               timeout=ALERT_TIMEOUT)
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up alert failed")


def _alert_soon(message: str, data: dict, kind: str = "kill_followup") -> None:
    """Send without holding up the kill reply."""
    task = asyncio.get_running_loop().create_task(_send_alert(message, data, kind))
    _bg.add(task)
    task.add_done_callback(_bg.discard)


async def first_pass(*, second_pass: bool = True) -> list[tuple[str, bool]]:
    """Run the hooks now; returns (line, alerted) pairs for the kill reply ([] = clean).
    ``alerted`` says the line was alerted now (a live or unknown order, a crash or a
    timeout); a "still holds" line is not, and waits for the second pass."""
    cancel_second_pass()                 # before any hook runs: one reconcile at a time
    try:
        await _snapshot([s.key for s in _hooks()])
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up: the state snapshot failed")
    try:
        problems, failures = await _run_pass(skip_restarted=False)
    except Exception:  # noqa: BLE001 - the kill switch must never fail here
        logger.exception("Kill follow-up could not run")
        problems, failures = {}, {"kill_followup": "the follow-up could not run"}
    lines = _lines(problems, failures)
    if lines:
        await _journal("Kill follow-up (first pass, re-checked in about a minute): "
                       + "; ".join(lines), "warning",
                       {"problems": problems, "failures": failures, "pass": 1})
    urgent = {k: [p for p in ps if QUIET_MARKER not in p] for k, ps in problems.items()}
    urgent = {k: ps for k, ps in urgent.items() if ps}
    alerted = set(_lines(urgent, failures))
    if alerted:
        _alert_soon("After the kill switch: " + "; ".join(_lines(urgent, failures))
                    + ". An order may still be live: check the broker.",
                    {"problems": urgent, "failures": failures, "pass": 1})
    if second_pass:
        schedule_second_pass()
    return [(line, line in alerted) for line in lines]


FALLBACK_LINE = "kill_followup: the follow-up could not run"


def could_not_run() -> list[tuple[str, bool]]:
    """The kill switch's own fallback when first_pass itself raised: alerted, and the
    second pass is still scheduled (it may work a minute later)."""
    try:
        _alert_soon("After the kill switch the follow-up could not run: check the "
                    "positions and orders at the broker.", {"pass": 1})
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up fallback alert failed")
    try:
        schedule_second_pass()
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up: the second pass could not be scheduled")
    return [(FALLBACK_LINE, True)]


async def second_pass(delay: float | None = None) -> list[str]:
    """The one re-check after the delay: anything still unresolved is alerted."""
    await _sleep(SECOND_PASS_DELAY if delay is None else delay)
    try:
        problems, failures = await _run_pass(skip_restarted=True)
    except Exception:  # noqa: BLE001
        logger.exception("Kill follow-up (second pass) could not run")
        problems, failures = {}, {"kill_followup": "the follow-up could not run"}
    try:        # after the hooks: they book a strategy's own close at its price first
        from app.engine.kill_records import close_flat_records
        await close_flat_records()
    except Exception:  # noqa: BLE001 - the five-minute expiry pass retries
        logger.exception("Kill follow-up: the trade-record re-check failed")
    from app.engine.kill_exposure import check_and_alert
    await check_and_alert()             # a short left without its long: said again, loudly
    lines = _lines(problems, failures)
    if lines:
        message = ("After the kill switch, still unresolved a minute later: "
                   + "; ".join(lines) + ". Check the positions and orders at the broker.")
        await _journal(message, "error", {"problems": problems, "failures": failures,
                                          "pass": 2})
        await _send_alert(message, {"problems": problems, "failures": failures, "pass": 2})
    else:
        await _journal("Kill follow-up: everything reconciled a minute after the kill",
                       "info", {"pass": 2})
    return lines


def second_pass_pending() -> bool:
    """A second pass is scheduled (for the reply's ``followup_recheck``)."""
    return _second is not None and not _second.done()


def cancel_second_pass() -> None:
    """Cancel a pending second pass. Its hook tasks are NOT cancelled: they finish, and
    the next pass waits on them."""
    global _second
    if _second is not None and not _second.done():
        _second.cancel()
    _second = None


def schedule_second_pass() -> None:
    """One pending second pass at a time: a new kill restarts the minute."""
    global _second
    cancel_second_pass()
    try:
        _second = asyncio.get_running_loop().create_task(second_pass())
    except RuntimeError:
        _second = None


async def shutdown() -> None:
    """App shutdown, before the workers stop and the trader lock goes: drop the pending
    second pass, give running hooks SHUTDOWN_WAIT to finish, then cancel them (each
    booking is one transaction, #188)."""
    task = _second
    cancel_second_pass()
    if task is not None:
        try:
            await task
        except BaseException:  # noqa: BLE001 - cancelled, or it failed: shutting down
            pass
    hooks = [t for t in _running.values()
             if not t.done() and t.get_loop() is asyncio.get_running_loop()]
    if hooks:
        _, pending = await asyncio.wait(hooks, timeout=SHUTDOWN_WAIT)
        for t in pending:
            logger.warning("Kill follow-up: a reconcile still running at shutdown; "
                           "cancelled")
            t.cancel()


def reset_state() -> None:
    """Tests."""
    cancel_second_pass()
    for task in list(_running.values()):
        if not task.done():
            task.cancel()
    _running.clear()
    _locks.clear()
    _at_kill.clear()
