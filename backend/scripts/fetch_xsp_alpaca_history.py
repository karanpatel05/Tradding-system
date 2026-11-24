"""Download the history for the long XSP fly backtest (read-only market data).

Per trading day from --start: the XSP 0DTE option 5-minute trade bars from Alpaca's
market-data API for the strikes around the 09:45 spot (body K-1..K+1 and their 10-point
wings, +-1), with:
  * spot path: Alpaca SPY 5-minute SIP bars scaled to XSP by the previous day's
    (SPX close / 10) / (SPY close) ratio (Alpaca has no index data);
  * settlement: the official SPX daily close / 10 (Tastytrade daily candles).
Writes data_dir/days/YYYYMMDD.json and data_dir/spot_5m.json. Places no orders.

    cd backend && ../.venv/bin/python -m scripts.fetch_xsp_alpaca_history --start 2024-03-01
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL",
                      f"sqlite+aiosqlite:///{Path(tempfile.mkdtemp()) / 'fetch.db'}")
ET = ZoneInfo("America/New_York")
DATA = "https://data.alpaca.markets"


async def _get(client, path, params, headers, tries=5):
    for i in range(tries):
        r = await client.get(f"{DATA}{path}", params=params, headers=headers)
        if r.status_code == 429:
            await asyncio.sleep(2 + 2 * i)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"rate limited: {path}")


async def _paged(client, path, params, headers, key):
    out, token = [], None
    while True:
        p = dict(params, **({"page_token": token} if token else {}))
        j = await _get(client, path, p, headers)
        out.append(j.get(key) or {})
        token = j.get("next_page_token")
        if not token:
            return out


async def main(start: date, end: date, out_dir: Path) -> None:
    import httpx

    from app.broker import alpaca_client as ac
    from app.strategies.iron_fly import logic as L
    (out_dir / "days").mkdir(parents=True, exist_ok=True)
    h = ac.headers()
    # SPX daily closes from Tastytrade (official index close).
    from app.tastytrade.streamer import get_streamer
    st = get_streamer()
    spx = await st.candles("SPX", "1d", start=datetime.combine(start - timedelta(days=10),
                           datetime.min.time(), tzinfo=timezone.utc), max_seconds=60)
    await st.teardown()
    spx_close = {datetime.fromtimestamp(b["time"] / 1000, timezone.utc).date().isoformat(): b["close"]
                 for b in spx}
    async with httpx.AsyncClient(timeout=30) as c:
        s0 = (start - timedelta(days=10)).isoformat()
        # The free data plan refuses SIP from the last 15 minutes: cap the end.
        cap = datetime.now(timezone.utc) - timedelta(minutes=20)
        e0 = min(datetime.combine(end + timedelta(days=1), datetime.min.time(),
                                  tzinfo=timezone.utc), cap).strftime("%Y-%m-%dT%H:%M:%SZ")
        daily = [b for pg in await _paged(c, "/v2/stocks/SPY/bars",
                                          {"timeframe": "1Day", "start": s0, "end": e0,
                                           "feed": "sip", "adjustment": "raw", "limit": 10000},
                                          h, "bars") for b in pg]
        spy_close = {b["t"][:10]: b["c"] for b in daily}
        m5 = [b for pg in await _paged(c, "/v2/stocks/SPY/bars",
                                       {"timeframe": "5Min", "start": start.isoformat(),
                                        "end": e0, "feed": "sip", "adjustment": "raw",
                                        "limit": 10000}, h, "bars") for b in pg]
        days = sorted({b["t"][:10] for b in daily if start.isoformat() <= b["t"][:10]
                       <= end.isoformat()})
        spot_bars, prev = [], None
        by_day: dict[str, list] = {}
        for b in m5:
            t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
            by_day.setdefault(t.date().isoformat(), []).append((t, b))
        meta = {}
        all_days = sorted(spy_close)
        for d in days:
            i = all_days.index(d)
            pd_ = all_days[i - 1] if i > 0 else None
            if pd_ is None or pd_ not in spx_close or d not in spx_close:
                continue
            ratio = (spx_close[pd_] / 10.0) / spy_close[pd_]
            rows = by_day.get(d) or []
            for t, b in rows:
                spot_bars.append({"time": int(t.timestamp() * 1000), "open": b["o"] * ratio,
                                  "high": b["h"] * ratio, "low": b["l"] * ratio,
                                  "close": b["c"] * ratio})
            b945 = next((b for t, b in rows if t.hour == 9 and t.minute == 45), None)
            if b945 is None:
                continue
            meta[d] = {"spot_945": b945["o"] * ratio, "ratio": ratio,
                       "settle": spx_close[d] / 10.0}
        json.dump(spot_bars, open(out_dir / "spot_5m.json", "w"))
        print(f"{len(meta)} days with spot + settlement; fetching options...", flush=True)
        for d, m in meta.items():
            path = out_dir / "days" / f"{d.replace('-', '')}.json"
            if path.exists():
                continue
            k0 = math.floor(m["spot_945"] + 0.5)
            dd = date.fromisoformat(d)
            calls = {k0 + x for x in (-1, 0, 1, 9, 10, 11)}
            puts = {k0 + x for x in (-1, 0, 1, -9, -10, -11)}
            syms = {f"XSP{dd:%y%m%d}C{int(k * 1000):08d}": ("C", k) for k in calls}
            syms |= {f"XSP{dd:%y%m%d}P{int(k * 1000):08d}": ("P", k) for k in puts}
            pages = await _paged(c, "/v1beta1/options/bars",
                                 {"symbols": ",".join(sorted(syms)), "timeframe": "5Min",
                                  "start": d, "end": (dd + timedelta(days=1)).isoformat(),
                                  "limit": 10000}, h, "bars")
            bars: dict[str, list] = {}
            for pg in pages:
                for sym, bl in pg.items():
                    bars.setdefault(sym, []).extend(bl)
            contracts = {}
            for sym, (r, k) in syms.items():
                out = []
                for b in bars.get(sym, []):
                    t = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                    out.append({"time": int(t.timestamp() * 1000), "open": b["o"],
                                "high": b["h"], "low": b["l"], "close": b["c"],
                                "volume": b.get("v", 0)})
                contracts[sym] = {"right": r, "strike": k, "5m": out, "1m": []}
            json.dump({"date": d, **m, "body_guess": k0, "contracts": contracts},
                      open(path, "w"))
            n = {s: len(v["5m"]) for s, v in contracts.items()}
            body = (n[f"XSP{dd:%y%m%d}C{k0 * 1000:08d}"], n[f"XSP{dd:%y%m%d}P{k0 * 1000:08d}"])
            print(d, "K", k0, "body bars", body, "nonzero", sum(1 for v in n.values() if v),
                  flush=True)
    del L


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=date.fromisoformat, default=date(2024, 3, 1))
    ap.add_argument("--end", type=date.fromisoformat, default=date(2026, 11, 24))
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent
                    / "data_cache" / "xsp_bt_alpaca")
    a = ap.parse_args()
    asyncio.run(main(a.start, a.end, a.out))
