"""Broker readiness = the Tastytrade OAuth pair verifies (token refresh probe).
Single source of truth for the auth gate, /status, the tt card, and strategy pause
conditions. A background refresher (main.py lifespan) keeps the sync
`is_ready_cached()` view fresh for non-async call sites.

Probe behaviour (stale-while-revalidate, single-flight):

* ``probe()`` with any cached result returns it immediately — even when it is older
  than ``_TTL`` — and, if stale, schedules at most one background refresh. Hot paths
  (the ``/api/auth/status`` badge poll, ``is_ready()``) therefore never wait on a live
  Tastytrade token refresh.
* Only a cold call (nothing cached yet, ``_cache["at"] == 0``) awaits, and it waits at
  most ``_WAIT_TIMEOUT`` seconds; past that it caches and returns ``"rejected: timeout"``
  (always treated as stale, so the next call schedules a retry) while the refresh keeps
  running in the background and overwrites the cache when it lands.
* ``probe(force=True)`` (connect / creds save / resume) runs a real fresh probe,
  bounded by the same ``_WAIT_TIMEOUT``. Concurrent forced calls share one probe; a
  forced call supersedes an in-flight *background* refresh (which may hold a session
  built from older creds), and that older refresh can no longer overwrite the newer
  result. A forced timeout returns ``"rejected: timeout"`` without clobbering an
  existing cached result.
* Every refresh is itself bounded by ``_PROBE_TIMEOUT`` so a hung request can never
  wedge the single-flight slot.

Alerts on a state change (each refresh's result, ``_note_result``), never per probe:

* the stored login revoked (``invalid_grant``, e.g. "Grant deactivated"): at once, since
  it can't heal by itself; the user must re-authorize in the dashboard's API tab;
* any other rejection (an outage answering in HTML, a timeout): after
  ``ERROR_STREAK`` rejected results in a row, so a single blip stays quiet;
* back to ok after an alert: one "recovered" alert.

One alert per new state; the same state is never alerted twice in a row.

While the app waits between login tries (``app.tastytrade.session``) a refresh tries nothing.
A background one then repeats the last attempt's error, and counts it only if that attempt
wasn't counted yet; a forced one answers ``"waiting: next try at ..."`` and changes nothing.
"""
from __future__ import annotations

import asyncio
import time

_cache: dict = {"result": None, "at": 0.0}
_TTL = 300.0
_WAIT_TIMEOUT = 5.0      # longest any caller waits on a live refresh
_PROBE_TIMEOUT = 20.0    # hard bound on a single background refresh
TIMEOUT_RESULT = "rejected: timeout"
_WAITING = "waiting: "

_inflight: asyncio.Task | None = None   # the refresh new callers join
_tasks: set[asyncio.Task] = set()       # strong refs (incl. superseded refreshes):
                                        # asyncio only holds tasks weakly
_inflight_forced = False
_counted: tuple | None = None           # the login attempt whose result was counted last
_gen = 0            # generation handed to each new refresh
_written_gen = 0    # generation of the last refresh that wrote the cache

ERROR_STREAK = 2    # rejected results in a row before a (non-grant) rejection alerts
_alert = {"streak": 0, "alerted": None, "started": False}
# alerted: the kind last alerted ("grant"/"error"); started: the first result since this
# process started was journaled (the alert state is in memory: after a restart the log's
# last line could otherwise still say "rejected" while it's connected)
_alert_tasks: set[asyncio.Task] = set()


class _Repeat(str):
    """A result that is no news: nothing was tried for it."""


def result_kind(result: str | None) -> str | None:
    """None (not configured), "ok", "grant" (a login the user must fix: revoked, a
    mismatched secret, an unreadable setting) or "error"."""
    if result is None or result == "ok":
        return result
    if ("invalid_grant" in result or "invalid_client" in result
            or _UNPARSABLE in result):
        return "grant"
    return "error"


def _note_result(result: str | None) -> None:
    """Alert on a change of state (see the module docstring). Never raises."""
    kind = result_kind(result)
    if kind is None:
        return
    if not _alert["started"]:
        _alert["started"] = True
        if kind == "ok":
            _journal_only("Tastytrade connected (checked at startup).")
    if kind == "ok":
        _alert["streak"] = 0
        if _alert["alerted"] is not None:
            _alert["alerted"] = None
            _send("tastytrade_recovered", "Tastytrade is connected again: market data and "
                  "the strategies' entries are back to normal.", "info")
        return
    _alert["streak"] += 1
    if kind == "grant":
        message = ("Tastytrade login rejected: " + (explain(result) or "") + " Fix it in "
                   "the dashboard's API tab: until then there is no market data, so XSP "
                   "and QQQ entries wait and send no order.")
    elif _alert["streak"] >= ERROR_STREAK:
        message = ((explain(result) or "Tastytrade is not answering normally.") + " Market "
                   "data is unavailable, so entries wait and send no order; it is "
                   "re-checked every few minutes.")
    else:
        return
    if _alert["alerted"] == kind:
        return
    _alert["alerted"] = kind
    _send("tastytrade_rejected", message, "error")


def _journal_only(message: str) -> None:
    async def run() -> None:
        try:
            from app.services.journal import log_event
            await log_event(message, category="system", level="info")
        except Exception:  # noqa: BLE001
            pass
    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return
    _alert_tasks.add(task)
    task.add_done_callback(_alert_tasks.discard)


def _send(kind: str, message: str, level: str) -> None:
    async def run() -> None:
        try:
            from app.services.journal import log_event
            await log_event(message, category="system", level=level)
        except Exception:  # noqa: BLE001
            pass
        try:
            from app.services.alerts import send_alert
            await asyncio.wait_for(send_alert(kind, message), timeout=10)
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("Tastytrade state alert failed")
    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return
    _alert_tasks.add(task)
    task.add_done_callback(_alert_tasks.discard)


TT_KEYS = frozenset({"TT_PROVIDER_SECRET", "TT_REFRESH_TOKEN"})
_UNPARSABLE = "unparsable in .env"


def config_problem() -> str | None:
    """Why the Tastytrade pair isn't configured, in words (None when it is). Names the
    setting, never its value."""
    from app import settings_file
    from app.config import get_settings
    s = get_settings()
    if s.tt_provider_secret and s.tt_refresh_token:
        return None
    bad = settings_file.unparsable_keys(TT_KEYS)
    if bad:
        return (f"{' and '.join(sorted(bad))} {_UNPARSABLE} (a quote or other character "
                "the settings reader can't parse): re-save it from the API tab")
    missing = [n for n, v in (("the Tastytrade client secret (TT_PROVIDER_SECRET)",
                               s.tt_provider_secret),
                              ("the refresh token (TT_REFRESH_TOKEN)", s.tt_refresh_token))
               if not v]
    return " and ".join(missing) + " missing in .env: save them from the API tab"


def explain(result: str | None) -> str | None:
    """A rejected probe in plain words (None when ok or not configured)."""
    if result is None or result == "ok":
        return None
    if _UNPARSABLE in result:
        return result.removeprefix("rejected: ")
    if result.startswith(_WAITING):
        return f"Tastytrade didn't answer the last try; {result.removeprefix(_WAITING)}."
    if "invalid_client" in result:
        return ("Client secret mismatch: the secret doesn't match the refresh token's "
                "OAuth app. Save the client secret of the same app the grant was made in.")
    if "invalid_grant" in result:
        return ("The refresh token's grant was revoked or expired: create ONE new grant in "
                "Tastytrade's OAuth app and save its refresh token (don't regenerate after).")
    if result == TIMEOUT_RESULT:
        return "Tastytrade didn't answer in time."
    return "Tastytrade is not answering normally (" + result.removeprefix(
        "rejected: ")[:120] + ")."


async def _do_probe(force: bool) -> str | None:
    from app.config import get_settings
    s = get_settings()
    if not (s.tt_provider_secret and s.tt_refresh_token):
        problem = config_problem()
        # Present but unreadable is a broken setting (alerted); never set is just "off".
        return f"rejected: {problem}" if problem and _UNPARSABLE in problem else None
    try:
        from app.tastytrade.session import Waiting, allow_one_try, get_tt_session
        sess = await get_tt_session()
        if sess is None:
            return None
        if force:
            from app.tastytrade.streamer import get_streamer
            allow_one_try()
            get_streamer().wait.press()
        try:
            await sess.refresh(force=True)
        except Waiting as e:
            if force:
                return _Repeat(f"{_WAITING}next try at {sess.wait.next_try()}")
            result = f"rejected: {str(e)[:200]}"
            return _Repeat(result) if _counted == (id(sess), sess.tries) else _count(sess, result)
        except Exception as e:  # noqa: BLE001
            return _count(sess, f"rejected: {str(e)[:200]}")
        return _count(sess, "ok")
    except Exception as e:  # noqa: BLE001 — surfaced, not raised
        return f"rejected: {str(e)[:200]}"


def _count(sess, result: str) -> str:
    global _counted
    _counted = (id(sess), getattr(sess, "tries", None))
    return result


async def _run(gen: int, force: bool) -> str | None:
    global _written_gen
    try:
        result = await asyncio.wait_for(_do_probe(force), _PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        result = TIMEOUT_RESULT
    if isinstance(result, _Repeat) and result.startswith(_WAITING):
        return result
    if gen >= _written_gen:   # a newer (forced) probe already wrote: don't clobber it
        _written_gen = gen
        _cache.update(result=result, at=time.monotonic())
        try:
            if not isinstance(result, _Repeat):
                _note_result(result)
        except Exception:  # noqa: BLE001 - alerting must never break the probe
            pass
    return result


def _ensure_task(force: bool) -> asyncio.Task:
    """Return the shared in-flight refresh, starting one if needed (single-flight)."""
    global _inflight, _inflight_forced, _gen
    loop = asyncio.get_running_loop()
    task = _inflight
    if task is not None and not task.done() and task.get_loop() is loop \
            and (_inflight_forced or not force):
        return task
    _gen += 1
    task = loop.create_task(_run(_gen, force), name="tt-probe")
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    _inflight, _inflight_forced = task, force
    return task


def _is_stale() -> bool:
    return _cache["result"] == TIMEOUT_RESULT \
        or time.monotonic() - _cache["at"] >= _TTL


async def probe(force: bool = False) -> str | None:
    cold = _cache["at"] == 0.0
    if not force and not cold:
        if _is_stale():
            _ensure_task(False)
        return _cache["result"]
    task = _ensure_task(force)
    try:
        return await asyncio.wait_for(asyncio.shield(task), _WAIT_TIMEOUT)
    except asyncio.TimeoutError:
        if _cache["at"] == 0.0:   # still cold: cache the timeout so polls stop waiting
            _cache.update(result=TIMEOUT_RESULT, at=time.monotonic())
        return TIMEOUT_RESULT


async def is_ready() -> bool:
    return (await probe()) == "ok"


def is_ready_cached() -> bool:
    return _cache["result"] == "ok"


async def refresher() -> None:
    """Lifespan task: keep the cached probe fresh (every 60s)."""
    while True:
        try:
            await probe()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(60)
