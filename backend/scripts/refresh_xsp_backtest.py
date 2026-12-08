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
about six trading days of 5-minute bars). Publishing waits until 75 minutes after the
close, after the XSP fly's settlement read.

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


def refresh(through: date, calendar_client, data_client=None, *, app_client=None,
            dry_run: bool = False, rebuild=_rebuild, fetch=None) -> bool:
    """Add every complete session after the stored spot's last day, through ``through``,
    then republish. True when ``through`` is in the published backtest (or isn't a
    session). ``data_client`` is unused (option bars go through scripts.xsp_full_bt_data)."""
    out = data.OUT
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("An XSP backtest refresh is already running.")
            return False
        spot = data.load_spot()
        last = date.fromisoformat(max(spot))
        sessions = _exchange_sessions(calendar_client, last + timedelta(days=1), through)
        saved = json.loads(data.SETTLE_STORE.read_text()) if data.SETTLE_STORE.exists() else {}
        unsettled = _unsettled(spot, saved)
        if not sessions and not unsettled:
            print(f"XSP backtest already through {last}; nothing to add through {through}.")
            return True
        own = app_client is None
        app_client = app_client or httpx.Client(base_url=APP_URL, timeout=30)
        try:
            xsp = app_bars(app_client, "XSP", "5m")
            settles = daily_settles(app_bars(app_client, "SPX", "1d"))
        finally:
            if own:
                app_client.close()
        # Stored days still settled at the 15:55 bar (their SPX close wasn't out yet).
        filled = {d: settles[d] for d in unsettled if d in settles}
        new_days, added = [], []
        for sess in sessions:
            bars, why = session_bars(xsp, sess)
            if bars is None:
                print(f"{sess['date']}: skipped ({why}); later days wait for it", flush=True)
                break
            new_days.append(bars)
            added.append(sess["date"])
        if not added and not filled:
            return False
        if added:
            print(f"adding {', '.join(added)}" + (" (dry run: nothing written)" if dry_run else ""),
                  flush=True)
        if filled:
            print(f"official settlement now available for {', '.join(sorted(filled))}", flush=True)
        if dry_run:
            return (through.isoformat() in added or not sessions) and len(filled) == len(unsettled)
        if not added:                       # only settlements to correct
            saved.update(filled)
            _atomic(data.SETTLE_STORE, json.dumps(saved, indent=1, sort_keys=True))
            rebuild(out)
            print("XSP backtest republished with the official settlements.", flush=True)
            return len(filled) == len(unsettled)
        append_spot(data.SPOT_STORE, data.SEED_CSV, new_days)
        missing_settle = [d for d in added if d not in settles]
        # The official settlement for every stored day the app has a daily close for (the
        # earlier cache only covers days through 2026-11-20).
        days_known = set(spot) | set(added)
        saved.update({d: v for d, v in settles.items() if d in days_known})
        _atomic(data.SETTLE_STORE, json.dumps(saved, indent=1, sort_keys=True))
        if missing_settle:
            print(f"no SPX daily close yet for {missing_settle}: settling those days at the "
                  "XSP 15:55 bar close until a later run", flush=True)
        # Option bars for the new days (5-minute for entry, 1-minute for the stop test).
        fetch = fetch or _fetch_options
        fetch()
        rebuild(out)
        print(f"XSP backtest published through {added[-1]}.", flush=True)
        return through.isoformat() in added and not missing_settle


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
def refresh_after_close(refresh_fn, calendar_client, *, scheduled: bool) -> None:
    """Like scripts.daily_backtest.refresh_after_close, but publishes 75 minutes after the
    close so the fly's 16:00-17:01 settlement read is never disturbed."""
    from scripts.daily_backtest import ET
    while True:
        now = datetime.now(ET)
        day = now.date()
        sessions = _exchange_sessions(calendar_client, day, day)
        if not sessions:
            refresh_fn(day, calendar_client)        # catch up through the last session
            return
        close = datetime.combine(day, time.fromisoformat(sessions[0]["close"]), ET)
        due = close + PUBLISH_DELAY
        if now >= due:
            complete = refresh_fn(day, calendar_client)
            if scheduled and not complete:
                raise RuntimeError(f"The {day} XSP backtest is pending a complete session.")
            return
        refresh_fn(day - timedelta(days=1), calendar_client)
        if not scheduled:
            return
        print(f"Waiting to publish the {day} session at {due:%H:%M %Z}.", flush=True)
        while (remaining := (due - datetime.now(ET)).total_seconds()) > 0:
            sleep(min(remaining, 60))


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
