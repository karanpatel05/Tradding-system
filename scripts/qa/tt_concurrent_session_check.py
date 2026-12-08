#!/usr/bin/env python3
"""ADR-0009 item 5: does a second process on the live Tastytrade OAuth pair disturb the
live service? Manual check, see docs/process/testing.md ("Manual check: concurrent
Tastytrade sessions"). The USER runs it; auto mode doesn't let QA read credentials.

Schedule (the user's approved rerun window, a weekday after hours, ET):
  start 17:15:00-17:20:00   refuses outside that window
  +0-10 min   baseline      the live service alone
  +10-15 min  token         a second session mints an access token
  +15-30 min  stream        ...and opens its own DXLink stream on QQQ/SPY
  +30-40 min  recovery      second session closed; the live service must look like baseline
  (after 17:15: XSP's 16:00 settlement read and the 17:00 backtest publish are done)

A DXLink drop in the live log whose close reason is 1012 "Service Restart" (Tastytrade
restarting its streaming server; it happens several times a day with no second session)
is recorded but doesn't abort. Any other drop, or one whose close reason can't be found,
still aborts.

Read-only on the live service: GET /health, /api/positions, /api/auth/status and
/api/market/quotes (QQQ/SPY bid/ask/last every 2 s; the XSP index price is reported
only, it doesn't tick after hours), plus new auth/stream error lines in its log. Before starting it refuses unless /health says
trader:true, no app position is open and com.karan.spreadlive is not running. It
closes the second session at once if the live quotes freeze, live auth drops twice in a
row, or an error line appears.

It never places orders, never imports the app, writes nothing but its optional
metrics report, and never prints or logs the OAuth pair (only whether it was found).

    .venv/bin/python scripts/qa/tt_concurrent_session_check.py \
        --env /Users/karanpatel/Tradding-system/backend/.env --report ~/tt_check.json

`--dry-run --minutes 3,1,2,2` runs the watcher with no Tastytrade session and no
credentials, at any time (QA uses it to test the script).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import time
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ET = ZoneInfo("America/New_York")
REPO = Path(__file__).resolve().parents[2]
SCHEDULE = [("baseline", 10), ("token", 5), ("stream", 15), ("recovery", 10)]  # minutes
START_FROM, START_BY = dtime(17, 15), dtime(17, 20)
XSP_FRESH_S = 60
FREEZE_MIN_S = 60.0       # after-hours quotes are sparser than at the open
# Lines that mean a session or stream problem: they abort the run and fail it.
STRONG = re.compile(r"\b401\b|\b403\b|\b429\b|unauthori[sz]ed|invalid_grant|"
                    r"session limit|too many|DXLink connection dropped|DXLink connect failed|"
                    r"reconnect", re.IGNORECASE)
# ...and only on Tastytrade/DXLink lines: Alpaca's own 429s/403s in the same log are not
# what this check measures.
TT_LINE = re.compile(r"tastytrade|dxlink|dxfeed|streamer|oauth", re.IGNORECASE)
DROP = re.compile(r"DXLink connection dropped|DXLink connect failed", re.IGNORECASE)
# The close reason follows a drop in its traceback, e.g.
# "WebSocketDisconnect: (<CloseReason.SERVICE_RESTART: 1012>, 'Service Restart')".
CLOSE = re.compile(r"WebSocketDisconnect: \(<CloseReason\.(\w+): (\d+)>")
SERVICE_RESTART = "1012"
CLOSE_WAIT_S = 15.0       # a drop whose close reason isn't seen by then counts as a failure
# A new log record ("WARNING:trading.x:..."). Python logging writes a record and its
# traceback in one block, so a drop's own close reason comes before the next record.
RECORD = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):")


def log(msg: str) -> None:
    print(f"{datetime.now(ET):%H:%M:%S} ET  {msg}", flush=True)


def read_pair(env_path: Path) -> tuple[str, str]:
    """TT_PROVIDER_SECRET / TT_REFRESH_TOKEN from the env file. Never printed."""
    values = {}
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values.get("TT_PROVIDER_SECRET", ""), values.get("TT_REFRESH_TOKEN", "")


class Watch:
    """Read-only observations of the live service."""

    def __init__(self, args):
        self.args = args
        self.changes: list[float] = []       # times a QQQ/SPY bid/ask/last changed
        self.xsp_changes: list[float] = []   # times the XSP index price changed
        self.read_failures: list[str] = []
        self.auth: list[tuple[float, bool, str]] = []
        self.log_hits: list[tuple[float, str]] = []
        self.service_restarts: list[tuple[float, str]] = []   # 1012 drops: recorded only
        self._open_drop: tuple[float, str] | None = None      # drop whose traceback we're in
        self.second_quotes = 0
        self.second_error: str | None = None

    async def quotes_loop(self):
        last, last_xsp = None, None
        async with httpx.AsyncClient(base_url=self.args.live_url, timeout=5) as c:
            while True:
                try:
                    q = (await c.get("/api/market/quotes",
                                     params={"symbols": "QQQ,SPY,XSP"})).json()["quotes"]
                    now = time.time()
                    snap = tuple((s, q[s].get("bid"), q[s].get("ask"), q[s].get("price"))
                                 for s in ("QQQ", "SPY"))
                    xsp = q["XSP"].get("price")
                    if last is not None and snap != last:
                        self.changes.append(now)
                    if last_xsp is not None and xsp != last_xsp:
                        self.xsp_changes.append(now)
                    last, last_xsp = snap, xsp
                except Exception as exc:  # noqa: BLE001 - keep watching
                    self.read_failures.append(f"{datetime.now(ET):%H:%M:%S} quotes "
                                              f"{type(exc).__name__}")
                await asyncio.sleep(2)

    async def auth_loop(self):
        async with httpx.AsyncClient(base_url=self.args.live_url, timeout=10) as c:
            while True:
                try:
                    r = (await c.get("/api/auth/status")).json()
                    self.auth.append((time.time(), bool(r.get("connected")),
                                      str(r.get("detail") or r.get("conn_state") or "")))
                except Exception as exc:  # noqa: BLE001
                    self.auth.append((time.time(), False, f"status read failed: {exc!r}"))
                await asyncio.sleep(15)

    async def log_loop(self):
        path = Path(self.args.live_log).expanduser()
        offset = path.stat().st_size if path.exists() else 0
        while True:
            if path.exists():
                if path.stat().st_size < offset:
                    offset = 0                    # rotated
                with path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read().decode("utf-8", "replace")
                    offset = fh.tell()
                self.scan(chunk.splitlines(), time.time())
            await asyncio.sleep(5)

    def scan(self, lines: list[str], now: float) -> None:
        """Classify new log lines. A DXLink drop takes its close reason only from its own
        traceback (the lines before the next log record): 1012 Service Restart is
        recorded only; any other reason, none in its traceback, or none within
        CLOSE_WAIT_S counts. A close line outside a drop's traceback is ignored."""
        for line in lines:
            if self._open_drop is not None:
                t, drop = self._open_drop
                m = CLOSE.search(line)
                if m:
                    name, code = m.group(1), m.group(2)
                    note = f"{drop[:100]} [close {name} {code}]"
                    (self.service_restarts if code == SERVICE_RESTART
                     else self.log_hits).append((t, note))
                    self._open_drop = None
                    continue
                if not RECORD.match(line):
                    continue                          # still inside the drop's traceback
                self.log_hits.append((t, f"{drop[:100]} [no close reason in its traceback]"))
                self._open_drop = None                # then handle this new record below
            if DROP.search(line):
                self._open_drop = (now, line[:140])
            elif STRONG.search(line) and TT_LINE.search(line):
                self.log_hits.append((now, line[:140]))
        if self._open_drop is not None and now - self._open_drop[0] > CLOSE_WAIT_S:
            t, drop = self._open_drop
            self.log_hits.append((t, f"{drop[:100]} [no close reason found]"))
            self._open_drop = None

    def window(self, start: float, end: float) -> dict:
        ts = [t for t in self.changes if start <= t < end]
        edges = [start, *ts, end]
        auth = [ok for t, ok, _ in self.auth if start <= t < end]
        return {"quote_changes_per_min": round(len(ts) / max((end - start) / 60, 1e-9), 1),
                "max_gap_s": round(max(b - a for a, b in zip(edges, edges[1:])), 1),
                "auth_samples": len(auth),
                "auth_not_connected": sum(1 for ok in auth if not ok),
                "log_hits": [line for t, line in self.log_hits if start <= t < end],
                "service_restarts_1012": len([1 for t, _ in self.service_restarts
                                              if start <= t < end])}


async def second_session(args, watch: Watch, open_stream: asyncio.Event, stop: asyncio.Event):
    """Mint a token; on `open_stream` also open a DXLink stream; close on `stop`."""
    from tastytrade import DXLinkStreamer, Session
    from tastytrade.dxfeed import Quote

    secret, refresh = read_pair(Path(args.env))
    session = Session(provider_secret=secret, refresh_token=refresh)

    def scrub(text: str) -> str:
        """Never let an SDK error that echoes the request put the pair in the output."""
        for value in (secret, refresh):
            if value:
                text = text.replace(value, "***")
        return text
    try:
        await session.refresh()
        log("second session: access token minted")
        await asyncio.wait([asyncio.create_task(open_stream.wait()),
                            asyncio.create_task(stop.wait())],
                           return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            return
        async with DXLinkStreamer(session) as dx:
            await dx.subscribe(Quote, ["QQQ", "SPY"])
            log("second session: DXLink stream open")

            async def count():
                async for _ in dx.listen(Quote):
                    watch.second_quotes += 1
            counter = asyncio.create_task(count())
            await stop.wait()
            counter.cancel()
    except Exception as exc:  # noqa: BLE001 - recorded, never raised into the watcher
        watch.second_error = scrub(f"{type(exc).__name__}: {exc}")[:200]
        log(f"second session error: {watch.second_error}")
    finally:
        try:
            await session._client.aclose()
        except Exception:  # noqa: BLE001
            pass
        log("second session: closed")


def abort_reason(watch: Watch, base: dict, since: float) -> str | None:
    now = time.time()
    last = max([t for t in watch.changes if t >= since] or [since])
    limit = max(FREEZE_MIN_S, 3 * base["max_gap_s"])
    if base["quote_changes_per_min"] >= 5 and now - last > limit:
        return f"live quotes frozen for {now - last:.0f}s (limit {limit:.0f}s)"
    recent = [(ok, d) for t, ok, d in watch.auth if t >= since][-2:]
    if len(recent) == 2 and not any(ok for ok, _ in recent):   # one blip isn't enough
        return f"live auth not connected twice in a row ({recent[-1][1]})"
    new = [line for t, line in watch.log_hits if t >= since]
    if new:
        return f"new live log line: {new[0]}"
    return None


def preflight(args) -> str | None:
    """Refusal reason, or None. All read-only."""
    try:
        with httpx.Client(base_url=args.live_url, timeout=10) as c:
            health = c.get("/health").json()
            body = c.get("/api/positions").json()
    except Exception as exc:  # noqa: BLE001
        return f"live service unreachable: {exc!r}"
    if health.get("trader") is not True:
        return f"/health trader is {health.get('trader')!r}, not true"
    positions = body.get("positions")
    # An unreadable account comes back as [] with a note: never take that as flat.
    if body.get("note") or not isinstance(positions, list):
        return f"positions unreadable: {body.get('note')!r}"
    if positions:
        return f"{len(positions)} app position(s) open"
    running = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
    for line in running.splitlines():
        parts = line.split()
        if parts and parts[-1] == "com.karan.spreadlive" and parts[0] != "-":
            return "com.karan.spreadlive is running again: stop and ask the PM"
    return None


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--env", default=str(REPO / "backend" / ".env"))
    p.add_argument("--live-url", default="http://127.0.0.1:8765")
    p.add_argument("--live-log", default="~/Library/Logs/trading-system.err.log")
    p.add_argument("--dry-run", action="store_true",
                   help="no Tastytrade session, no credentials, any time: test the watcher")
    p.add_argument("--minutes", default="10,5,15,10", help="dry run only: phase lengths")
    p.add_argument("--report", default=None, help="metrics JSON path (no secrets)")
    args = p.parse_args()

    now = datetime.now(ET)
    if args.dry_run:
        t, ends = time.time(), []
        for (name, _), m in zip(SCHEDULE, (float(x) for x in args.minutes.split(","))):
            t += m * 60
            ends.append((name, t))
    else:
        if now.weekday() >= 5 or not (START_FROM <= now.time() <= START_BY):
            log("refusing: start on a weekday between 17:15:00 and 17:20:00 ET")
            return 2
        t, ends = time.time(), []
        for name, minutes in SCHEDULE:
            t += minutes * 60
            ends.append((name, t))
    refusal = preflight(args)
    if refusal and args.dry_run:
        log(f"(dry run: a real run would refuse: {refusal})")
    elif refusal:
        log(f"refusing: {refusal}")
        return 2
    if not args.dry_run:
        secret, refresh = read_pair(Path(args.env))
        found = bool(secret) and bool(refresh)
        del secret, refresh
        log(f"OAuth pair found in {args.env}: {'yes' if found else 'NO'} (values never shown)")
        if not found:
            return 2

    watch = Watch(args)
    loops = [asyncio.create_task(c()) for c in (watch.quotes_loop, watch.auth_loop,
                                                 watch.log_loop)]
    phases: dict[str, tuple[float, float]] = {}
    verdict, why = "PASS", ""
    open_stream, stop = asyncio.Event(), asyncio.Event()
    second = None

    async def phase(name: str, end_ts: float, base: dict | None) -> bool:
        nonlocal verdict, why
        t0 = time.time()
        log(f"phase {name} until {datetime.fromtimestamp(end_ts, ET):%H:%M:%S}")
        while time.time() < end_ts:
            await asyncio.sleep(max(0.0, min(30.0, end_ts - time.time())))
            w = watch.window(max(t0, time.time() - 30), time.time())
            log(f"  {name}: quote changes/min {w['quote_changes_per_min']}, max gap "
                f"{w['max_gap_s']}s, auth down {w['auth_not_connected']}/{w['auth_samples']}, "
                f"second-session quotes {watch.second_quotes}")
            if base is not None:
                reason = abort_reason(watch, base, t0)
                if reason:
                    verdict, why = "FAIL", reason
                    log(f"ABORT: {reason}")
                    phases[name] = (t0, time.time())
                    return False
        phases[name] = (t0, time.time())
        return True

    try:
        (_, b_end), (_, t_end), (_, s_end), (_, r_end) = ends
        await phase("baseline", b_end, None)
        base = watch.window(*phases["baseline"])
        log(f"baseline: {base['quote_changes_per_min']} quote changes/min, "
            f"max gap {base['max_gap_s']}s")
        if base["quote_changes_per_min"] < 5:
            verdict, why = "INCONCLUSIVE", "too few live quote changes in the baseline"
        if not args.dry_run:
            second = asyncio.create_task(second_session(args, watch, open_stream, stop))
        if await phase("token", t_end, base):
            open_stream.set()
            await phase("stream", s_end, base)
        stop.set()                                  # closes the second session
        if second is not None:
            await asyncio.wait_for(second, timeout=20)
        await phase("recovery", r_end, None)
        if watch.xsp_changes:
            xsp_age = time.time() - watch.xsp_changes[-1]
            xsp_fresh, xsp_text = xsp_age <= XSP_FRESH_S, f"last changed {xsp_age:.0f}s ago"
        else:
            xsp_fresh, xsp_text = False, "never changed during the run"
        log(f"XSP index price {xsp_text}: {'fresh' if xsp_fresh else 'NOT FRESH'}")
        # Reported only: the XSP index doesn't tick after hours.
        if verdict == "PASS":
            for name in ("token", "stream"):
                w = watch.window(*phases[name])
                if w["quote_changes_per_min"] < 0.5 * base["quote_changes_per_min"]:
                    verdict, why = "FAIL", f"{name}: quote changes fell below half the baseline"
                elif w["max_gap_s"] > max(30.0, 2 * base["max_gap_s"]):
                    verdict, why = "FAIL", f"{name}: longest quote gap {w['max_gap_s']}s"
                elif w["auth_not_connected"] > base["auth_not_connected"] + 1:
                    verdict, why = "FAIL", f"{name}: live auth not connected " \
                                           f"{w['auth_not_connected']} times"
                elif w["log_hits"]:
                    verdict, why = "FAIL", f"{name}: new auth/stream log lines"
        if watch.second_error and verdict == "PASS":
            why = f"(second session error, live unaffected: {watch.second_error})"
    finally:
        stop.set()
        for t in loops:
            t.cancel()

    summary = {"date": f"{datetime.now(ET):%Y-%m-%d}", "verdict": verdict, "why": why,
               "dry_run": args.dry_run, "second_session_quotes": watch.second_quotes,
               "second_session_error": watch.second_error,
               "live_read_failures": watch.read_failures,
               "service_restarts_1012": [f"{datetime.fromtimestamp(t, ET):%H:%M:%S} {line}"
                                         for t, line in watch.service_restarts],
               "phases": {k: {"start": f"{datetime.fromtimestamp(a, ET):%H:%M:%S}",
                              **watch.window(a, b)} for k, (a, b) in phases.items()}}
    print(json.dumps(summary, indent=2))
    if args.report:
        Path(args.report).expanduser().write_text(json.dumps(summary, indent=2))
    log(f"VERDICT: {verdict} {why}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
