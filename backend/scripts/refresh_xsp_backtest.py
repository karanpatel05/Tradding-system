"""Keep the XSP full backtest current: each trading day after the close, add the day and
republish the files the Strategies page serves (data_cache/xsp_full_bt: summary.json schema
1, xsp_full_backtest_days.csv, xsp_full_backtest_trades.json, report.md).

Read-only market data, no orders, no app DB or .env writes:
  * XSP 5-minute index bars and the SPX daily close (official XSP settlement = SPX close
    / 10) from the RUNNING app's GET /api/market/bars (Tastytrade; reading through the app
    never opens a second Tastytrade session);
  * the exchange calendar and 0DTE option bars from Alpaca (read-only GETs).
Days are added in order. A day whose bars are missing or incomplete is skipped and logged,
never filled in, and nothing after it is added until a later run finds it (the app keeps
about six trading days of 5-minute bars). On a session day no work happens from 60 minutes
before the open (08:30) until 75 minutes after the close (the entry, market hours and the fly's
settlement read); an incomplete day exits 0 with a warning and the next run retries.

    cd backend && ../.venv/bin/python -m scripts.refresh_xsp_backtest --dry-run
    cd backend && ../.venv/bin/python -m scripts.refresh_xsp_backtest            # catch up now
    cd backend && ../.venv/bin/python -m scripts.refresh_xsp_backtest --scheduled  # launchd
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import sleep

import httpx

from scripts import xsp_full_bt_data as data

APP_URL = os.environ.get("XSP_APP_URL", "http://127.0.0.1:8765")
PUBLISH_DELAY = timedelta(minutes=75)      # after the close; the fly reads its settlement first
# The variants the report reads (see scripts/xsp_full_bt_report.py).
RUNS = {
    "carry15_1m": ["--carry-minutes", "15", "--stop-bars", "1"],
    "carry15": ["--carry-minutes", "15"],
    "strict_1m": ["--stop-bars", "1"],
    "carry15_1m_confirm": ["--carry-minutes", "15", "--stop-bars", "1", "--confirm"],
    "carry15_confirm": ["--carry-minutes", "15", "--confirm", "--width", "0.05",
                        "--fee", "0.55"],
}


# --------------------------------------------------------------------------- inputs
def app_headers() -> dict[str, str]:
    """The refresher's token for GET /api/market/bars once the app login is on
    (ADR-0023). Read from its 0600 file (made by scripts/install_backtest_refresh.py);
    sent only as a header, never printed. No file: no header (an open paper app)."""
    from app.auth import session as app_login
    try:
        raw = app_login.read_private(app_login.secrets_dir() / app_login.REFRESHER_TOKEN_FILE,
                                     limit=512)
    except app_login.UnsafeFile as exc:
        print(f"WARNING: not sending the refresher token: {exc}", file=sys.stderr)
        return {}
    token = (raw or b"").strip().decode("ascii", "replace")
    return {"X-Refresher-Token": token} if token else {}


def app_bars(client: httpx.Client, symbol: str, interval: str) -> list[dict]:
    r = client.get("/api/market/bars", params={"symbol": symbol, "interval": interval})
    r.raise_for_status()
    body = r.json()
    bars = body.get("bars") if isinstance(body, dict) else None
    if not isinstance(bars, list):
        raise ValueError(f"unexpected /api/market/bars reply for {symbol} {interval}")
    return bars


def session_bars(bars: list[dict], session: dict) -> tuple[list[dict] | None, str]:
    """The regular-session 5-minute bars of one exchange session (09:30 to the close), or
    (None, why) when the day is incomplete. Bars after the close are dropped."""
    day = date.fromisoformat(session["date"])
    open_t = datetime.combine(day, time.fromisoformat(session["open"]), data.ET)
    close_t = datetime.combine(day, time.fromisoformat(session["close"]), data.ET)
    out = []
    for b in bars:
        t = datetime.fromtimestamp(b["time"] / 1000, data.ET)
        if open_t <= t < close_t:
            out.append({**b, "t": t})
    out.sort(key=lambda b: b["t"])
    want = int((close_t - open_t).total_seconds() // 300)
    if not out:
        return None, "no XSP 5-minute bars for the day"
    starts = {b["t"] for b in out}
    if open_t + timedelta(minutes=15) not in starts:
        return None, "XSP 09:45 bar missing"
    if close_t - timedelta(minutes=5) not in starts:
        return None, f"XSP bars end at {out[-1]['t']:%H:%M}, before the {close_t:%H:%M} close"
    if len(out) < want - 2:                 # tolerate a stray missing mid-day bar
        return None, f"only {len(out)} of {want} XSP 5-minute bars"
    return out, ""


def daily_settles(bars: list[dict]) -> dict[str, float]:
    """{YYYY-MM-DD: SPX close / 10}. Tastytrade stamps a daily candle at 00:00 UTC of its
    session date (checked against 60 official settlements: exact)."""
    from datetime import timezone
    return {datetime.fromtimestamp(b["time"] / 1000, timezone.utc).date().isoformat():
            round(float(b["close"]) / 10.0, 4) for b in bars if b.get("close")}


def _csv_row(b: dict) -> list:
    t = b["t"].astimezone(data.CT).strftime("%Y-%m-%d %H:%M:%S")
    return [t, b["open"], b["high"], b["low"], b["close"], b.get("volume") or 0.0]


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp",
                                     encoding="utf-8", newline="") as f:
        tmp = Path(f.name)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def append_spot(store: Path, seed: Path | None, new_days: list[list[dict]]) -> None:
    """Append the new days' bars to the store (seeded once from the original export),
    rewriting it atomically."""
    if store.exists():
        text = store.read_text()
    elif seed is not None and seed.exists():
        text = "".join(ln for ln in seed.read_text().splitlines(keepends=True)
                       if not ln.startswith("#") and ln.strip())
    else:
        raise FileNotFoundError(f"no XSP spot store at {store} and no export to seed it")
    if not text.endswith("\n"):
        text += "\n"
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for day in new_days:
        for b in day:
            w.writerow(_csv_row(b))
    _atomic(store, text + buf.getvalue())


# --------------------------------------------------------------------------- refresh
def _exchange_sessions(calendar_client, start: date, end: date) -> list[dict]:
    from scripts.daily_backtest import exchange_sessions
    return exchange_sessions(calendar_client, start, end)


def _rebuild(out: Path) -> None:
    """Re-run the variants, the reconciliation and the report into ``out``."""
    env = {k: v for k, v in os.environ.items() if k != "XSP_5M_CSV"}   # the store is the source
    env["XSP_BT_DATA"] = str(data.DATA_ROOT)
    py = [sys.executable, "-m"]
    cwd = Path(__file__).resolve().parent.parent
    for name, args in RUNS.items():
        subprocess.run(py + ["scripts.xsp_full_bt", *args, "--out", str(out / name)],
                       check=True, env=env, cwd=cwd)
    subprocess.run(py + ["scripts.xsp_full_bt_reconcile", "--run", str(out / "carry15")],
                   check=True, env=env, cwd=cwd, stdout=subprocess.DEVNULL)
    subprocess.run(py + ["scripts.xsp_full_bt_report", "--dest", str(out),
                         "--md", str(out / "report.md")], check=True, env=env, cwd=cwd)


def _published_through(out: Path) -> str | None:
    """Last day the served files include: the marker a successful publish writes, else
    (before the first refresh) the published summary's period."""
    marker = out / "published.json"
    if marker.exists():
        return json.loads(marker.read_text()).get("through")
    summary = out / "summary.json"
    if summary.exists():
        return (json.loads(summary.read_text()).get("period") or {}).get("last")
    return None


class Deferred(Exception):
    """A catch-up reached the quiet window before finishing: stop, write nothing more."""


def refresh(through: date, calendar_client, data_client=None, *, app_client=None,
            dry_run: bool = False, rebuild=_rebuild, fetch=None,
            not_after: datetime | None = None, now_fn=None) -> bool:
    """Add every complete session after the stored spot's last day, through ``through``,
    then republish. Also republishes when the served files are behind the stored spot (a
    previous rebuild failed) or a stored day just got its official settlement. True when
    ``through`` is published with its official settlement (or isn't a session).
    ``data_client`` is unused (option bars go through scripts.xsp_full_bt_data).

    ``not_after`` (the morning catch-up): the quiet window's start. The time is checked
    before the app reads, before any write and before the option fetch and rebuild; once
    it is reached the run stops ("deferred"), so a late catch-up never runs into the
    entry. A deferral after the stores were written leaves the marker behind them, so the
    next run republishes."""
    out = data.OUT
    now_fn = now_fn or (lambda: datetime.now(data.ET))

    def check(stage: str) -> None:
        if not_after is not None and now_fn() >= not_after:
            raise Deferred(f"deferred before {stage}: the XSP quiet window starts at "
                           f"{not_after:%H:%M} ET")
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("An XSP backtest refresh is already running.")
            return False
        spot = data.load_spot()
        last = max(spot)
        sessions = _exchange_sessions(calendar_client, date.fromisoformat(last) + timedelta(days=1),
                                      through)
        saved = json.loads(data.SETTLE_STORE.read_text()) if data.SETTLE_STORE.exists() else {}
        unsettled = _unsettled(spot, saved)
        published = _published_through(out)
        behind = published is None or published < last
        need_through = any(s["date"] == through.isoformat() for s in sessions)
        if not sessions and not unsettled and not behind:
            print(f"XSP backtest already through {last}; nothing to add through {through}.")
            return True
        added, new_days, filled, settles = [], [], {}, {}
        if sessions or unsettled:
            check("reading the app's bars")
            own = app_client is None
            app_client = app_client or httpx.Client(base_url=APP_URL, timeout=30,
                                                     headers=app_headers())
            try:
                xsp = app_bars(app_client, "XSP", "5m")
                settles = daily_settles(app_bars(app_client, "SPX", "1d"))
            finally:
                if own:
                    app_client.close()
            # Stored days still settled at the 15:55 bar (their SPX close wasn't out yet).
            filled = {d: settles[d] for d in unsettled if d in settles}
            for sess in sessions:
                bars, why = session_bars(xsp, sess)
                if bars is None:
                    print(f"{sess['date']}: skipped ({why}); later days wait for it", flush=True)
                    break
                new_days.append(bars)
                added.append(sess["date"])
        missing_settle = [d for d in added if d not in settles]
        still_unsettled = [d for d in unsettled if d not in filled]
        complete = ((not need_through or through.isoformat() in added)
                    and not missing_settle and not still_unsettled)
        if not added and not filled and not behind:
            return False
        if added:
            print(f"adding {', '.join(added)}" + (" (dry run: nothing written)" if dry_run else ""),
                  flush=True)
        if filled:
            print(f"official settlement now available for {', '.join(sorted(filled))}", flush=True)
        if behind and not added:
            print(f"served files end at {published}, the stored spot at {last}: republishing",
                  flush=True)
        if dry_run:
            return complete
        check("writing the stores")
        if added:
            append_spot(data.SPOT_STORE, data.SEED_CSV, new_days)
        if added or filled:
            # The official settlement for every stored day the app has a daily close for
            # (the earlier cache only covers days through 2026-11-20).
            days_known = set(spot) | set(added)
            saved.update({d: v for d, v in settles.items() if d in days_known})
            _atomic(data.SETTLE_STORE, json.dumps(saved, indent=1, sort_keys=True))
        if missing_settle:
            print(f"no SPX daily close yet for {missing_settle}: settling those days at the "
                  "XSP 15:55 bar close until a later run", flush=True)
        # Option bars for any stored day without them (5-minute entry, 1-minute stops), then
        # republish. The marker is written only after a successful rebuild, so a failed one
        # is retried by the next run even though the day is already stored.
        check("fetching option bars")
        (fetch or _fetch_options)()
        check("rebuilding")
        rebuild(out)
        now_through = added[-1] if added else last
        _atomic(out / "published.json", json.dumps({"through": now_through}))
        print(f"XSP backtest published through {now_through}.", flush=True)
        return complete


def _unsettled(spot: dict, saved: dict, recent: int = 15) -> list[str]:
    """Recent stored days with no official settlement yet: not in the settle store and not
    in the earlier cache's day file (which carries the official close through 2026-11-20)."""
    out = []
    for d in sorted(spot)[-recent:]:
        if d in saved:
            continue
        old = data.OLD_CACHE / f"{d.replace('-', '')}.json"
        if old.exists() and json.loads(old.read_text()).get("settle"):
            continue
        out.append(d)
    return out


def _fetch_options() -> None:
    need, _ = data.plan()
    if need:
        asyncio.run(data.fetch(need))
    asyncio.run(data.fetch_1m(data.plan_1m()))


# --------------------------------------------------------------------------- schedule
# No refresh work from this long before the open (08:30 on a normal day) until close + 75.
OPEN_MARGIN = timedelta(minutes=60)


def refresh_after_close(refresh_fn, calendar_client, *, scheduled: bool, now_fn=None,
                        sleep_fn=sleep) -> None:
    """Like scripts.daily_backtest.refresh_after_close, with two differences.

    No work at all (app reads, Alpaca fetches, rebuilds) on a session day from 60 minutes
    before the open (08:30) until close + 75 min: that covers the run-up to the 09:45
    entry, market hours and the fly's settlement read (close to close + 61 min). A
    catch-up for the previous session runs only before that window (the 06:15 start) and
    re-checks the time before each stage, deferring if it reaches the window. A start
    inside the window is deferred: a scheduled run waits (no work) to publish at
    close + 75 min; a manual run exits 0.

    A session still incomplete at publish time (bars delayed, aged out, or no SPX close
    yet) is logged loudly and the run exits 0: launchd's KeepAlive then restarts only real
    crashes, and the next 06:15 run retries."""
    from scripts.daily_backtest import ET
    now_fn = now_fn or (lambda: datetime.now(ET))
    while True:
        now = now_fn()
        day = now.date()
        # 08:30-14:15 on a weekday is inside the quiet window on every trading day, early
        # closes included (a 13:00 close ends it at 14:15): wait without even reading the
        # calendar (a holiday just waits a few hours, harmlessly).
        sure_quiet_end = datetime.combine(day, time(14, 15), ET)
        if day.weekday() < 5 and datetime.combine(day, time(8, 30), ET) <= now < sure_quiet_end:
            if not scheduled:
                print("XSP backtest refresh deferred: inside the quiet window (08:30 ET "
                      "until close + 75 min). Run it again after that.", flush=True)
                return
            while (remaining := (sure_quiet_end - now_fn()).total_seconds()) > 0:
                sleep_fn(min(remaining, 60))
            continue
        sessions = _exchange_sessions(calendar_client, day, day)
        if not sessions:
            refresh_fn(day, calendar_client)        # catch up through the last session
            return
        open_t = datetime.combine(day, time.fromisoformat(sessions[0]["open"]), ET)
        close = datetime.combine(day, time.fromisoformat(sessions[0]["close"]), ET)
        due = close + PUBLISH_DELAY
        if now >= due:
            if not refresh_fn(day, calendar_client):
                print(f"WARNING: the {day} XSP backtest session is not complete yet (see "
                      "above); the next scheduled run retries it.", flush=True)
            return
        if now < open_t - OPEN_MARGIN:
            try:
                refresh_fn(day - timedelta(days=1), calendar_client,
                           not_after=open_t - OPEN_MARGIN)
            except Deferred as exc:
                print(f"XSP backtest catch-up {exc}; it resumes after {due:%H:%M} ET.",
                      flush=True)
        elif not scheduled:
            print(f"XSP backtest refresh deferred: inside the quiet window "
                  f"({open_t - OPEN_MARGIN:%H:%M}-{due:%H:%M} ET: entry, market hours, "
                  "settlement). Run it again after that.", flush=True)
            return
        if not scheduled:
            return
        print(f"Waiting to publish the {day} session at {due:%H:%M %Z}.", flush=True)
        while (remaining := (due - now_fn()).total_seconds()) > 0:
            sleep_fn(min(remaining, 60))


def main() -> None:
    from app.broker import alpaca_client
    ap = argparse.ArgumentParser()
    ap.add_argument("--scheduled", action="store_true",
                    help="catch up, then wait for today's close + 75 min and publish")
    ap.add_argument("--dry-run", action="store_true",
                    help="show which days would be added; write nothing")
    a = ap.parse_args()
    with httpx.Client(base_url=alpaca_client.base_url(), headers=alpaca_client.headers(),
                      timeout=30) as cal:
        if a.dry_run:
            from scripts.daily_backtest import ET
            refresh(datetime.now(ET).date(), cal, dry_run=True)
            return
        refresh_after_close(refresh, cal, scheduled=a.scheduled)


if __name__ == "__main__":
    main()
