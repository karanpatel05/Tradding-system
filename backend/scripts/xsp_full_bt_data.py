"""Data for the full XSP 0DTE iron fly backtest (read-only market data; places no orders).

* Underlying: an IBKR XSP 5-minute CSV export (US/Central timestamps -> ET), at
  $XSP_5M_CSV or data_cache/xsp_5mins_3years.csv.
* Options: Alpaca historical XSP 0DTE 5-minute trade bars for the strikes the rules pick
  from the REAL XSP 09:45 ET spot (body K-2..K+2 and the 10-point wings +-2).
  Reuses the earlier cache (data_cache/xsp_bt_alpaca/days) when it already covers a
  day's body and wings; otherwise fetches into --out/days.

    cd backend && ../.venv/bin/python -m scripts.xsp_full_bt_data coverage
    cd backend && ../.venv/bin/python -m scripts.xsp_full_bt_data fetch
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL",
                      f"sqlite+aiosqlite:///{Path(tempfile.mkdtemp()) / 'fetch.db'}")
ET, CT = ZoneInfo("America/New_York"), ZoneInfo("America/Chicago")
DATA = "https://data.alpaca.markets"
BACKEND = Path(__file__).resolve().parent.parent
# Data root (git-ignored): XSP_BT_DATA, else HISTORY_CACHE_DIR (what the live app and its
# scheduled jobs use), else backend/data_cache.
DATA_ROOT = Path(os.environ.get("XSP_BT_DATA") or os.environ.get("HISTORY_CACHE_DIR")
                 or BACKEND / "data_cache")
OLD_CACHE = DATA_ROOT / "xsp_bt_alpaca" / "days"
OUT = DATA_ROOT / "xsp_full_bt"
# The XSP 5-minute index bars, in the IBKR export's format (US/Central timestamps). The
# daily refresh (scripts.refresh_xsp_backtest) keeps SPOT_STORE current, and once it exists
# it is the source. Before that: XSP_5M_CSV (the original export), else
# data_cache/xsp_5mins_3years.csv.
SPOT_STORE = OUT / "spot_5m.csv"
SETTLE_STORE = OUT / "settle.json"      # {date: official XSP settlement (SPX close / 10)}
SEED_CSV = Path(os.environ.get("XSP_5M_CSV") or DATA_ROOT / "xsp_5mins_3years.csv")
def spot_csv() -> Path:
    """The spot source right now (checked at call time: the refresh creates the store)."""
    return SPOT_STORE if SPOT_STORE.exists() else SEED_CSV


def load_spot(path: Path | None = None) -> dict[str, list[dict]]:
    """{YYYY-MM-DD (ET): [bar...]} with bar = {t (ET datetime of bar start), o, h, l, c}."""
    path = path or spot_csv()
    days: dict[str, list[dict]] = {}
    with open(path) as f:
        rows = [ln for ln in f if ln.strip() and not ln.startswith("#")]
    for r in csv.DictReader(rows):
        t = datetime.strptime(r["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CT).astimezone(ET)
        days.setdefault(t.date().isoformat(), []).append(
            {"t": t, "o": float(r["open"]), "h": float(r["high"]), "l": float(r["low"]),
             "c": float(r["close"])})
    for v in days.values():
        v.sort(key=lambda b: b["t"])
    return days


def body_strike(spot: float) -> int:
    return math.floor(spot + 0.5)          # nearest $1 strike, x.50 rounds up


def occ(d: date, right: str, k: int) -> str:
    return f"XSP{d:%y%m%d}{right}{int(k * 1000):08d}"


def leg_symbols(d: date, k: int) -> dict[str, str]:
    return {"short_call": occ(d, "C", k), "short_put": occ(d, "P", k),
            "long_call": occ(d, "C", k + 10), "long_put": occ(d, "P", k - 10)}


def spot_945(bars: list[dict]) -> float | None:
    b = next((b for b in bars if (b["t"].hour, b["t"].minute) == (9, 45)), None)
    return None if b is None else b["o"]


def day_file(d: str) -> Path | None:
    """Our fetched file first, else the earlier cache."""
    for base in (OUT / "days", OLD_CACHE):
        p = base / f"{d.replace('-', '')}.json"
        if p.exists():
            return p
    return None


def covered(d: str, k: int) -> bool:
    p = day_file(d)
    if p is None:
        return False
    have = json.loads(p.read_text())["contracts"]
    return all(s in have for s in leg_symbols(date.fromisoformat(d), k).values())


async def _get(client, path, params, headers, tries=6):
    for i in range(tries):
        r = await client.get(f"{DATA}{path}", params=params, headers=headers)
        if r.status_code == 429:
            await asyncio.sleep(2 + 2 * i)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"rate limited: {path}")


async def fetch(days: list[tuple[str, int]]) -> None:
    import httpx

    from app.broker import alpaca_client as ac
    h = ac.headers()
    (OUT / "days").mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=30) as c:
        for d, k in days:
            dd = date.fromisoformat(d)
            calls = {k + x for x in (-2, -1, 0, 1, 2, 8, 9, 10, 11, 12)}
            puts = {k + x for x in (-2, -1, 0, 1, 2, -8, -9, -10, -11, -12)}
            syms = {occ(dd, "C", s): ("C", s) for s in calls}
            syms |= {occ(dd, "P", s): ("P", s) for s in puts}
            bars: dict[str, list] = {}
            token = None
            while True:
                # Explicit UTC bounds (a bare next-day end can 403 on the free plan);
                # never inside the last 20 minutes.
                end = min(datetime.combine(dd, datetime.min.time(), tzinfo=timezone.utc)
                          + timedelta(hours=22),
                          datetime.now(timezone.utc) - timedelta(minutes=20))
                p = {"symbols": ",".join(sorted(syms)), "timeframe": "5Min",
                     "start": f"{d}T13:00:00Z", "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "limit": 10000}
                if token:
                    p["page_token"] = token
                j = await _get(c, "/v1beta1/options/bars", p, h)
                for sym, bl in (j.get("bars") or {}).items():
                    bars.setdefault(sym, []).extend(bl)
                token = j.get("next_page_token")
                if not token:
                    break
            contracts = {}
            for sym, (r, s) in syms.items():
                out = []
                for b in bars.get(sym, []):
                    t = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                    out.append({"time": int(t.timestamp() * 1000), "open": b["o"],
                                "high": b["h"], "low": b["l"], "close": b["c"],
                                "volume": b.get("v", 0), "trades": b.get("n"),
                                "vwap": b.get("vw")})
                contracts[sym] = {"right": r, "strike": s, "5m": out}
            (OUT / "days" / f"{d.replace('-', '')}.json").write_text(
                json.dumps({"date": d, "body_xsp": k, "source": "alpaca v1beta1 options bars",
                            "contracts": contracts}))
            n = sum(1 for v in contracts.values() if v["5m"])
            print(d, "K", k, "contracts with prints", n, "/", len(contracts), flush=True)


def plan() -> tuple[list[tuple[str, int]], dict]:
    spot = load_spot()
    need, info = [], {"days": len(spot), "no_945": [], "covered_by_old_cache": 0}
    for d, bars in sorted(spot.items()):
        s = spot_945(bars)
        if s is None:
            info["no_945"].append(d)
            continue
        k = body_strike(s)
        if covered(d, k):
            info["covered_by_old_cache"] += 1
        else:
            need.append((d, k))
    info["to_fetch"] = len(need)
    info["first_to_fetch"] = need[:3]
    info["last_to_fetch"] = need[-3:]
    return need, info


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["coverage", "fetch"])
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    need, info = plan()
    if a.cmd == "coverage":
        print(json.dumps(info, indent=1, default=str))
    else:
        asyncio.run(fetch(need[: a.limit] if a.limit else need))


async def fetch_1m(days: list[tuple[str, int]]) -> None:
    """1-minute trade bars for the 4 rule legs of each day (for the stop test)."""
    import httpx

    from app.broker import alpaca_client as ac
    h = ac.headers()
    (OUT / "days_1m").mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=30) as c:
        for d, k in days:
            path = OUT / "days_1m" / f"{d.replace('-', '')}.json"
            if path.exists():
                continue
            dd = date.fromisoformat(d)
            syms = leg_symbols(dd, k)
            end = min(datetime.combine(dd, datetime.min.time(), tzinfo=timezone.utc)
                      + timedelta(hours=22), datetime.now(timezone.utc) - timedelta(minutes=20))
            bars: dict[str, list] = {}
            token = None
            while True:
                p = {"symbols": ",".join(sorted(syms.values())), "timeframe": "1Min",
                     "start": f"{d}T13:00:00Z", "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "limit": 10000}
                if token:
                    p["page_token"] = token
                j = await _get(c, "/v1beta1/options/bars", p, h)
                for sym, bl in (j.get("bars") or {}).items():
                    bars.setdefault(sym, []).extend(bl)
                token = j.get("next_page_token")
                if not token:
                    break
            out = {}
            for sym in syms.values():
                out[sym] = [{"time": int(datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                                         .timestamp() * 1000), "open": b["o"], "high": b["h"],
                             "low": b["l"], "close": b["c"], "volume": b.get("v", 0),
                             "trades": b.get("n")} for b in bars.get(sym, [])]
            path.write_text(json.dumps({"date": d, "body_xsp": k, "1m": out}))
            print(d, {s[-9:]: len(v) for s, v in out.items()}, flush=True)


def plan_1m() -> list[tuple[str, int]]:
    spot = load_spot()
    out = []
    for d, bars in sorted(spot.items()):
        s = spot_945(bars)
        f = day_file(d)
        if s is None or f is None or d < "2024-02-01":
            continue
        out.append((d, body_strike(s)))
    return out


if __name__ == "__main__" and os.environ.get("XSP_FETCH_1M"):
    asyncio.run(fetch_1m(plan_1m()))
