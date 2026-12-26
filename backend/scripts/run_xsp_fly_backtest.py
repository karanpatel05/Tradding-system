"""XSP iron fly: historical replay on REAL option trade prints.

``run``       replays the live IronFlyRunner per session on real XSP 0DTE trade candles
              (prints treated as the mid, flat modeled bid/ask ``--width``).
``validate``  data checks on the fetched legs: print coverage, put-call parity,
              convergence to intrinsic at the close.
``calibrate`` Black-Scholes-on-VIX1D vs real prints (shown it underprices; not used for
              results).

The runner writes session rows, so this script ALWAYS uses a throwaway SQLite file and
refuses trading.db and trading-live.db.

Data (default backend/data_cache/xsp_bt): XSP_5m.json, XSP_1m.json, VIX1D_*.json,
calib_YYYYMMDD.json, legs/YYYYMMDD.json (per-session leg candles).

    cd backend
    ../.venv/bin/python -m scripts.run_xsp_fly_backtest validate
    ../.venv/bin/python -m scripts.run_xsp_fly_backtest run --bars 5 --width 0.05 --width 0.10
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# --- DB isolation: decided BEFORE any app import ------------------------------------
_TMP_DB = Path(tempfile.mkdtemp(prefix="xsp_bt_")) / "replay.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP_DB}"
_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
from scripts.real_db import real_database  # noqa: E402

if _real := real_database(os.environ["DATABASE_URL"]):  # pragma: no cover - belt and braces
    sys.exit(f"refusing to run against {_real}")

DEFAULT_DATA = _BACKEND / "data_cache" / "xsp_bt"


def _load(data: Path, name: str):
    return json.loads((data / name).read_text())


def calibrate(data: Path, skews: list[float], model_kw: dict) -> dict:
    from datetime import datetime

    from app.strategies.iron_fly.backtest import (BarSeries, ModelFeed, QuoteModel,
                                                      SimClock, rmse)
    out = {}
    for f in sorted(data.glob("calib_*.json")):
        c = json.loads(f.read_text())
        spot = BarSeries(_load(data, "XSP_1m.json"), 1)
        vol = BarSeries(_load(data, "VIX1D_1m.json"), 1)
        day = None
        res = {}
        for sk in skews:
            model = QuoteModel(skew=sk, **model_kw)
            feed = ModelFeed(SimClock(datetime.now()), spot, vol, model)
            per_leg, entry_model, entry_real = {}, {}, {}
            for role, leg in c["legs"].items():
                sym = leg["symbol"]
                right = sym[10]                     # ".XSP261120C714"
                strike = float(sym[11:])
                pairs = []
                for b in leg["bars"]:
                    t_end = datetime.fromtimestamp(b["time"] / 1000 + 59, tz=feed_tz())
                    day = t_end.date()
                    if not (t_end.hour * 60 + t_end.minute >= 9 * 60 + 45
                            and t_end.hour < 16):
                        continue
                    m = feed.model_mid(right, strike, t_end, day)
                    if m is not None:
                        pairs.append((m, b["close"]))
                    if t_end.strftime("%H:%M") <= "09:55" and m is not None:
                        entry_model.setdefault(role, []).append(m)
                        entry_real.setdefault(role, []).append(b["close"])
                per_leg[role] = {"n": len(pairs), "rmse": round(rmse(pairs), 4),
                                 "mean_model": round(sum(a for a, _ in pairs) / len(pairs), 4)
                                 if pairs else None,
                                 "mean_real": round(sum(b for _, b in pairs) / len(pairs), 4)
                                 if pairs else None}
            avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
            em = {r: avg(v) for r, v in entry_model.items()}
            er = {r: avg(v) for r, v in entry_real.items()}

            def credit(x):
                if any(x.get(r) is None for r in ("short_call", "short_put", "long_call",
                                                  "long_put")):
                    return None
                return round(x["short_call"] + x["short_put"] - x["long_call"]
                             - x["long_put"], 4)
            res[str(sk)] = {"legs": per_leg,
                            "entry_window_0945_0955": {
                                "model": {k: round(v, 4) for k, v in em.items()},
                                "real_trades": {k: round(v, 4) for k, v in er.items()},
                                "model_credit": credit(em), "real_credit": credit(er)}}
        out[str(day)] = {"body": c["body"], "spot_945": c["spot_945"], "by_skew": res}
    return out


def feed_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def _spot_file(data: Path, bars: int) -> str:
    return "spot_5m.json" if (data / "spot_5m.json").exists() else f"XSP_{bars}m.json"


def _days(data: Path, bars: int, since=None, until=None) -> list[dict]:
    out = []
    sub = "days" if (data / "days").is_dir() else "legs"
    for f in sorted((data / sub).glob("*.json")):
        day = json.loads(f.read_text())
        if since and day["date"] < since:
            continue
        if until and day["date"] > until:
            continue
        if bars == 1 and not any(c["1m"] for c in day["contracts"].values()):
            continue
        out.append(day)
    return out


def validate(data: Path) -> dict:
    """Coverage of short-leg prints, put-call parity on the body, close convergence."""
    from datetime import datetime, time, timedelta

    from app.strategies.iron_fly import calendar as cal
    from app.strategies.iron_fly.backtest import BarSeries
    spot = BarSeries(_load(data, _spot_file(data, 5)), 5)
    rows = []
    for day in _days(data, 5):
        d = datetime.fromisoformat(day["date"]).date()
        K = day.get("body") or day.get("body_guess")
        close = cal.close_time(d)
        settle_hit = spot.bar_at(close - timedelta(milliseconds=1))
        settle = day.get("settle") or (settle_hit[0]["close"] if settle_hit else None)
        cov, conv = {}, {}
        series = {}
        for sym, c in day["contracts"].items():
            bs = BarSeries(c["5m"], 5)
            series[(c["right"], c["strike"])] = bs
            n_bars = int((close - datetime.combine(d, time(9, 45), tzinfo=feed_tz()))
                         .total_seconds() // 300)
            have = sum(1 for t in bs.starts
                       if datetime.fromtimestamp(t / 1000, feed_tz()).time() >= time(9, 45))
            cov[f"{c['right']}{c['strike']:g}"] = round(have / n_bars, 3) if n_bars else None
            last = bs.last_close(close)
            if settle is not None and last is not None:
                iv = max(0.0, settle - c["strike"]) if c["right"] == "C" \
                    else max(0.0, c["strike"] - settle)
                conv[f"{c['right']}{c['strike']:g}"] = round(last - iv, 3)
        resid = []
        cs, ps = series.get(("C", K)), series.get(("P", K))
        if cs and ps:
            for t in set(cs.starts) & set(ps.starts):
                hit = spot.bar_at(datetime.fromtimestamp(t / 1000 + 299, feed_tz()))
                if hit:
                    resid.append(cs.by_start[t]["close"] - ps.by_start[t]["close"]
                                 - (hit[0]["close"] - K))
        resid.sort()
        # Spot implied by the body's call-put parity in the first bar from 09:45 (vs the
        # SPY-scaled estimate used to pick strikes).
        implied = None
        if cs and ps:
            t945 = int(datetime.combine(d, time(9, 45), tzinfo=feed_tz()).timestamp() * 1000)
            for t in sorted(set(cs.starts) & set(ps.starts)):
                if t >= t945:
                    implied = cs.by_start[t]["open"] - ps.by_start[t]["open"] + K
                    break
        rows.append({"date": day["date"], "body": K, "settle": settle,
                     "spot_945_est": day.get("spot_945"), "parity_spot_945": implied,
                     "coverage": cov,
                     "close_minus_intrinsic": conv,
                     "parity_n": len(resid),
                     "parity_median_resid": round(resid[len(resid) // 2], 3) if resid else None,
                     "parity_abs_p90": round(sorted(abs(x) for x in resid)[int(len(resid) * .9)
                                                                           - 1], 3)
                     if len(resid) > 9 else None})
    return {"sessions": rows}


def _parity_corrected(spot_bars: list[dict], days: list[dict], bars: int) -> list[dict]:
    """The spot path is SPY scaled to XSP (Alpaca has no index data). Shift each day's
    path so 09:45 equals the spot implied by the body's call-put parity (C - P + K) in
    the first bar from 09:45, when both legs printed; otherwise keep the estimate."""
    from datetime import datetime, time
    tz = feed_tz()
    offset: dict[str, float] = {}
    for day in days:
        d = datetime.fromisoformat(day["date"]).date()
        K = day.get("body_guess")
        c = next((v for v in day["contracts"].values()
                  if v["right"] == "C" and v["strike"] == K), None)
        p = next((v for v in day["contracts"].values()
                  if v["right"] == "P" and v["strike"] == K), None)
        if not (c and p and day.get("spot_945")):
            continue
        t945 = int(datetime.combine(d, time(9, 45), tzinfo=tz).timestamp() * 1000)
        cb = {b["time"]: b for b in c[f"{bars}m"]}
        pb = {b["time"]: b for b in p[f"{bars}m"]}
        both = sorted(t for t in set(cb) & set(pb) if t945 <= t < t945 + 15 * 60_000)
        if both:
            implied = cb[both[0]]["open"] - pb[both[0]]["open"] + K
            if abs(implied - day["spot_945"]) < 3:          # ignore a garbage print
                offset[day["date"]] = implied - day["spot_945"]
    out = []
    for b in spot_bars:
        dk = datetime.fromtimestamp(b["time"] / 1000, tz).date().isoformat()
        o = offset.get(dk, 0.0)
        out.append({**b, "open": b["open"] + o, "high": b["high"] + o,
                    "low": b["low"] + o, "close": b["close"] + o})
    return out


async def run(data: Path, bars: int, widths: list[float], params_kw: dict,
              since: str | None, until: str | None = None) -> dict:
    from sqlalchemy import delete

    from app.db.base import init_db, session_scope
    from app.db.models import TradeRecord, IronFlySession
    from app.strategies.iron_fly.backtest import BarSeries, aggregate, replay
    from app.strategies.iron_fly.params import IronFlyParams
    from app.strategies.iron_fly.runner import _params_dict

    await init_db()
    raw_spot = _load(data, _spot_file(data, bars))
    days = _days(data, bars, since, until)
    if (data / "days").is_dir():
        raw_spot = _parity_corrected(raw_spot, days, bars)
    spot = BarSeries(raw_spot, bars)
    params = IronFlyParams(ticker="XSP", **params_kw)
    results = {}
    for w in widths:
        async with session_scope() as s:       # each run starts from an empty store
            await s.execute(delete(IronFlySession))
            await s.execute(delete(TradeRecord))
        rows = await replay(days, spot, params, minutes=bars, width=w)
        results[str(w)] = {"aggregate": aggregate(rows), "sessions": rows}
    return {"basis": "real XSP 0DTE option trade prints; flat modeled bid/ask width",
            "bars_minutes": bars, "days": [d["date"] for d in days],
            "params": _params_dict(params), "by_width": results}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["calibrate", "validate", "run"])
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA)
    ap.add_argument("--bars", type=int, default=5, choices=[1, 5])
    ap.add_argument("--width", type=float, action="append",
                    help="flat bid/ask width around each print (index points)")
    ap.add_argument("--skew", type=float, action="append", help="calibrate only")
    ap.add_argument("--since", help="first session date (YYYY-MM-DD)")
    ap.add_argument("--until", help="last session date (YYYY-MM-DD)")
    ap.add_argument("--monitor-interval", type=float, default=1.0)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    if a.cmd == "calibrate":
        res = calibrate(a.data, a.skew or [0.0], {})
        res["note"] = "Black-Scholes on VIX1D vs real prints; not used for results."
    elif a.cmd == "validate":
        res = validate(a.data)
    else:
        res = asyncio.run(run(a.data, a.bars, a.width or [0.05, 0.10],
                              {"monitor_interval": a.monitor_interval}, a.since, a.until))
        res["note"] = ("Real XSP option TRADE prints treated as the mid with a flat modeled "
                       "spread; trades are not quotes. ~3 months of sessions.")
    text = json.dumps(res, indent=2, default=str)
    if a.out:
        a.out.write_text(text)
        print(f"wrote {a.out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
