"""Full XSP 0DTE iron fly backtest (research only; places no orders, touches no DB).

Rules (the live fly in PR #36):
  * Entry 09:45 ET. Body K = XSP spot rounded to the nearest $1 strike (x.50 rounds up),
    spot = the open of the IBKR XSP 09:45 ET 5-minute bar.
  * Sell the K call and K put, buy the K+10 call and K-10 put: one net-credit combo.
  * Each short leg: stop at 1.5x its entry fill, on the ask. Wings never stopped. No
    profit target. Everything else held to the cash settlement at the session close
    (16:00, or 13:00 on a half day) at intrinsic against the XSP close (close of the bar
    5 minutes before the session close).
  * Every NYSE trading day trades, half days included (ADR-0027): the session's own
    close comes from the shared calendar (app.services.trading_calendar), 13:00 on a
    half day. The live rules apply: at least MIN_MINUTES (60) from the 09:45 entry to
    the close, and the entry inside the fill cutoff min(15:00, close - 30 min). Stops
    are watched until the session close. Days with no usable print for any leg are
    skipped as data gaps.

Prices: Alpaca 5-minute XSP option TRADE bars. Trades are not quotes, so each print is
treated as the mid with a flat modeled bid/ask WIDTH per leg (bid = p - w/2, ask =
p + w/2). Entry: the combo fills at the natural (shorts at the bid, wings at the ask),
which is where the live mid-start / 0.05-concession ladder reaches at these widths.
Entry print = the first trade at/after 09:45 (the 09:45 bar's open); --carry-minutes
allows the last print from up to N minutes before 09:45 instead.
Stops: checked only on bars where the short traded (no print = no fresh data = no
stop, the stub/stale spirit). Triggered when the bar high + w/2 >= the stop level; fill
at the level, or at the bar open + w/2 when the bar opens through it (a gap).
``--confirm`` also requires a second observation at/over the level (the same bar's
close or the short's next print within 10 minutes), like the live two-quote check.

    cd backend && ../.venv/bin/python -m scripts.xsp_full_bt --width 0 --width 0.05 --width 0.10
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from scripts.xsp_full_bt_data import (ET, OLD_CACHE, OUT, SETTLE_STORE, day_file, leg_symbols,
                                      load_spot, spot_945)

MULT = 100
WING = 10
STOP_MULT = 1.5
MIN_MINUTES = 60                 # live min_minutes_to_close (ADR-0027: half days trade)
ENTRY = time(9, 45)
ENTRY_CUTOFF = time(15, 0)       # live entry fill cutoff: min(15:00, close - 30 min)
CUTOFF_BEFORE_CLOSE = timedelta(minutes=30)
SETTLE_BAR_BEFORE_CLOSE = timedelta(minutes=5)
# The compounding account's starting equity (user 2026-12-22: $3,000) and the capital
# per fly it sizes with: $3,000, the live unit the user chose on 2026-12-22
# (fund_allocation.UNIT_CAPITAL; that change lands in its own sizing PR). At least 1
# fly while equity covers the day's max loss; uncapped (live caps at 1). Display and
# analysis only; no live effect from this file.
START_EQUITY = 3000.0
CAPITAL_PER_FLY = 3000.0
ROLES = ("short_call", "short_put", "long_call", "long_put")


def session_close(d: str) -> datetime | None:
    """The day's session close (ET; 13:00 on a half day) from the shared calendar, or
    None when the exchange doesn't trade that day."""
    from app.services import trading_calendar
    return trading_calendar.session_close(date.fromisoformat(d))


def _bars(contract: dict, close: datetime) -> list[dict]:
    """Regular-session 5-minute bars (09:30 to the session close), ascending, ET ``t``."""
    out = []
    for b in contract.get("5m") or []:
        t = datetime.fromtimestamp(b["time"] / 1000, ET)
        if time(9, 30) <= t.time() and t < close:
            out.append({**b, "t": t})
    return sorted(out, key=lambda b: b["time"])


def prepare(spot_days: dict, carry_minutes: int) -> list[dict]:
    """Width-independent per-day inputs (or a skip with its reason and kind)."""
    settles = json.loads(SETTLE_STORE.read_text()) if SETTLE_STORE.exists() else {}
    days = []
    for d, sbars in sorted(spot_days.items()):
        row = {"date": d, "year": d[:4]}
        close = session_close(d)
        if close is None:
            days.append({**row, "status": "skip", "kind": "rule",
                         "reason": "not an NYSE trading day (shared calendar)"})
            continue
        t945 = datetime.combine(date.fromisoformat(d), ENTRY, tzinfo=ET)
        mins = (close - t945).total_seconds() / 60
        cutoff = min(datetime.combine(t945.date(), ENTRY_CUTOFF, tzinfo=ET),
                     close - CUTOFF_BEFORE_CLOSE)
        s = spot_945(sbars)
        settle_at = close - SETTLE_BAR_BEFORE_CLOSE
        row.update(spot_945=s, close_et=close.strftime("%H:%M"),
                   half_day=close.time() < time(16, 0))
        if mins < MIN_MINUTES:
            days.append({**row, "status": "skip", "kind": "rule",
                         "reason": f"early close {close:%H:%M} ET ({mins:.0f} min < {MIN_MINUTES})"})
            continue
        if t945 > cutoff:
            days.append({**row, "status": "skip", "kind": "rule",
                         "reason": f"09:45 is past the entry cutoff {cutoff:%H:%M} ET "
                                   "(min(15:00, close - 30 min))"})
            continue
        settle_bar = next((b for b in sbars if b["t"] == settle_at), None)
        if s is None or settle_bar is None:
            days.append({**row, "status": "skip", "kind": "gap",
                         "reason": f"XSP CSV missing the 09:45 or {settle_at:%H:%M} bar"})
            continue
        k = math.floor(s + 0.5)
        # Official XSP settlement (SPX close / 10, from the earlier cache's day file) when
        # known; otherwise the IBKR XSP close of the bar at close - 5 (15:55, 12:55 on a half day).
        official = None
        old = OLD_CACHE / f"{d.replace('-', '')}.json"
        if old.exists():
            official = json.loads(old.read_text()).get("settle")
        if not official:
            official = settles.get(d)       # SPX close / 10 saved by the daily refresh
        row.update(body=k, settle=official if official else settle_bar["c"],
                   settle_src="official SPX/10" if official else "IBKR settle-bar close",
                   ibkr_close=settle_bar["c"])
        one_min = {}
        f1 = OUT / "days_1m" / f"{d.replace('-', '')}.json"
        if f1.exists():
            one_min = json.loads(f1.read_text())["1m"]
        f = day_file(d)
        if f is None:
            days.append({**row, "status": "skip", "kind": "gap",
                         "reason": "no Alpaca option data for the day"})
            continue
        contracts = json.loads(f.read_text())["contracts"]
        if not any(c.get("5m") for c in contracts.values()):
            days.append({**row, "status": "skip", "kind": "gap",
                         "reason": "no Alpaca option data for the day"})
            continue
        syms = leg_symbols(date.fromisoformat(d), k)
        legs, missing = {}, []
        for role, sym in syms.items():
            bars = _bars(contracts.get(sym) or {}, close)
            entry = next((b for b in bars if b["t"] == t945), None)
            px, src = (entry["open"], "09:45 print") if entry else (None, None)
            if px is None and carry_minutes:
                prior = [b for b in bars if t945 - timedelta(minutes=carry_minutes) <= b["t"] < t945]
                if prior:
                    px, src = prior[-1]["close"], f"carried from {prior[-1]['t']:%H:%M} bar"
            if px is None or px <= 0:
                missing.append(role)
            b1 = []
            for b in one_min.get(sym) or []:
                tt = datetime.fromtimestamp(b["time"] / 1000, ET)
                if t945 <= tt < close:
                    b1.append({**b, "t": tt})
            legs[role] = {"symbol": sym, "entry_print": px, "entry_src": src,
                          "bars1": sorted(b1, key=lambda b: b["time"]),
                          "has_1m": sym in one_min,
                          "bars": [b for b in bars if b["t"] >= t945]}
        if missing:
            days.append({**row, "status": "skip", "kind": "gap",
                         "reason": "no usable entry print for " + ", ".join(missing)})
            continue
        p = {r: legs[r]["entry_print"] for r in ROLES}
        mid_credit = p["short_call"] + p["short_put"] - p["long_call"] - p["long_put"]
        row["mid_credit"] = round(mid_credit, 4)
        if not 0 < mid_credit < WING:
            days.append({**row, "status": "skip", "kind": "rule",
                         "reason": f"implausible mid credit {mid_credit:.2f}"})
            continue
        days.append({**row, "status": "ready", "legs": legs})
    return days


def _stop(bars: list[dict], level: float, half: float, confirm: bool, window: int = 10):
    """(time, fill) of the first stop on these bars, or None."""
    for i, b in enumerate(bars):
        if b["high"] + half < level - 1e-9:
            continue
        if confirm:
            nxt = bars[i + 1] if i + 1 < len(bars) else None
            if b["close"] + half >= level - 1e-9:
                return b["t"], max(level, b["open"] + half)
            if nxt and (nxt["t"] - b["t"]) <= timedelta(minutes=window) \
                    and nxt["high"] + half >= level - 1e-9:
                return nxt["t"], max(level, nxt["open"] + half)
            continue
        return b["t"], max(level, b["open"] + half)
    return None


def simulate(day: dict, width: float, fee: float, confirm: bool, bars_min: int = 5) -> dict:
    out = {k: v for k, v in day.items() if k != "legs"}
    if day["status"] != "ready":
        return out
    half = width / 2.0
    legs = day["legs"]
    fills = {r: (max(0.0, legs[r]["entry_print"] - half) if r.startswith("short")
                 else legs[r]["entry_print"] + half) for r in ROLES}
    net = fills["short_call"] + fills["short_put"] - fills["long_call"] - fills["long_put"]
    settle = day["settle"]
    k = day["body"]
    intrinsic = {"short_call": max(0.0, settle - k), "short_put": max(0.0, k - settle),
                 "long_call": max(0.0, settle - (k + WING)),
                 "long_put": max(0.0, (k - WING) - settle)}
    exits, stops, gross = {}, {}, 0.0
    for r in ROLES:
        if r.startswith("short"):
            level = STOP_MULT * fills[r]
            use1 = bars_min == 1 and legs[r]["has_1m"]
            series = legs[r]["bars1"] if use1 else legs[r]["bars"]
            hit = _stop(series, level, half, confirm, 2 if use1 else 10) \
                if level > 0 else None
            if hit:
                stops[r] = {"time": hit[0].strftime("%H:%M"), "level": round(level, 4),
                            "fill": round(hit[1], 4)}
                exits[r] = hit[1]
            else:
                exits[r] = intrinsic[r]
            gross += fills[r] - exits[r]
        else:
            exits[r] = intrinsic[r]
            gross += exits[r] - fills[r]
    n_contracts = 4 + len(stops)
    fees = fee * n_contracts
    pnl = gross * MULT - fees
    out.update(status="traded", net_credit=round(net, 4),
               max_loss=round((WING - net) * MULT + fee * 6, 2),
               fills={r: round(v, 4) for r, v in fills.items()},
               exits={r: round(v, 4) for r, v in exits.items()},
               entry_src={r: legs[r]["entry_src"] for r in ROLES},
               stops=stops, stop_call=int("short_call" in stops),
               stop_put=int("short_put" in stops), fees=round(fees, 2),
               pnl_gross=round(gross * MULT, 2), pnl=round(pnl, 2))
    return out




def max_drawdown(rows: list[dict], key: str = "pnl") -> dict:
    eq, peak, mdd, peak_d, trough_d, cur_peak_d = 0.0, 0.0, 0.0, None, None, None
    for r in rows:
        eq += r[key]
        if eq > peak:
            peak, cur_peak_d = eq, r["date"]
        if eq - peak < mdd:
            mdd, peak_d, trough_d = eq - peak, cur_peak_d, r["date"]
    return {"max_drawdown": round(mdd, 2), "peak": peak_d, "trough": trough_d}


def aggregate(rows: list[dict]) -> dict:
    tr = [r for r in rows if r["status"] == "traded"]
    pnl = [r["pnl"] for r in tr]
    wins, losses = [p for p in pnl if p > 0], [p for p in pnl if p <= 0]
    gaps = [r for r in rows if r.get("kind") == "gap"]
    rules = [r for r in rows if r.get("kind") == "rule"]
    gap_reasons = Counter(r["reason"].split(" for ")[0] if r["reason"].startswith("no usable")
                          else r["reason"] for r in gaps)
    gap_legs = Counter(leg.strip() for r in gaps if r["reason"].startswith("no usable")
                       for leg in r["reason"].split(" for ")[1].split(","))
    per_year = {}
    for y in sorted({r["year"] for r in rows}):
        yr = [r for r in tr if r["year"] == y]
        yp = [r["pnl"] for r in yr]
        per_year[y] = {"sessions": sum(1 for r in rows if r["year"] == y), "traded": len(yr),
                       "pnl": round(sum(yp), 2),
                       "win_rate": round(sum(1 for p in yp if p > 0) / len(yp), 4) if yp else None,
                       "avg_pnl": round(statistics.mean(yp), 2) if yp else None,
                       "stop_call_rate": round(sum(r["stop_call"] for r in yr) / len(yr), 4) if yr else None,
                       "stop_put_rate": round(sum(r["stop_put"] for r in yr) / len(yr), 4) if yr else None,
                       **max_drawdown(yr)}
    worst = sorted(tr, key=lambda r: r["pnl"])[:10]
    return {
        "sessions": len(rows), "traded": len(tr),
        "data_gap_skips": len(gaps), "rule_skips": len(rules),
        "data_gap_reasons": dict(gap_reasons), "data_gap_missing_legs": dict(gap_legs),
        "rule_skip_reasons": dict(Counter(r["reason"].split(" (")[0] for r in rules)),
        "total_pnl": round(sum(pnl), 2),
        "avg_pnl": round(statistics.mean(pnl), 2) if pnl else None,
        "median_pnl": round(statistics.median(pnl), 2) if pnl else None,
        "win_rate": round(len(wins) / len(pnl), 4) if pnl else None,
        "avg_win": round(statistics.mean(wins), 2) if wins else None,
        "avg_loss": round(statistics.mean(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / -sum(losses), 3) if losses and sum(losses) else None,
        "best_day": round(max(pnl), 2) if pnl else None,
        "worst_day": round(min(pnl), 2) if pnl else None,
        **max_drawdown(tr),
        "stop_hit_rate": {"short_call": round(sum(r["stop_call"] for r in tr) / len(tr), 4),
                          "short_put": round(sum(r["stop_put"] for r in tr) / len(tr), 4)}
        if tr else {},
        "stop_days": {"none": sum(1 for r in tr if not r["stops"]),
                      "one": sum(1 for r in tr if len(r["stops"]) == 1),
                      "both": sum(1 for r in tr if len(r["stops"]) == 2)},
        "avg_net_credit": round(statistics.mean(r["net_credit"] for r in tr), 4) if tr else None,
        "fees": round(sum(r["fees"] for r in tr), 2),
        "per_year": per_year,
        "worst_days": [{k: r[k] for k in ("date", "pnl", "body", "settle", "net_credit")}
                       | {"stops": list(r["stops"])} for r in worst],
    }


def equity_curve(rows: list[dict], start: float = START_EQUITY,
                 per: float = CAPITAL_PER_FLY) -> dict:
    """floor(equity / per) flies (at least 1 while equity covers one fly's max loss);
    a day equity can't cover is skipped (0 flies), not traded."""
    eq, curve, peak, mdd, stopped, skipped = start, [], start, 0.0, None, 0
    for r in rows:
        if r["status"] != "traded":
            continue
        n = math.floor(eq / per)
        if n < 1 and eq >= r["max_loss"]:
            n = 1
        if n < 1:
            stopped = stopped or r["date"]     # equity below that day's max loss
            skipped += 1
            curve.append({"date": r["date"], "flies": 0, "pnl": 0.0, "equity": eq,
                          "skipped": True})
            continue
        p = round(r["pnl"] * n, 2)
        eq = round(eq + p, 2)
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
        curve.append({"date": r["date"], "flies": n, "pnl": p, "equity": eq})
    return {"start": start, "per": per, "end": eq,
            "return_pct": round((eq / start - 1) * 100, 2),
            "max_drawdown": round(mdd, 2), "max_flies": max((c["flies"] for c in curve), default=0),
            "traded_days": sum(1 for c in curve if c["flies"]),
            "min_equity": min((c["equity"] for c in curve), default=start),
            "min_equity_date": min(curve, key=lambda c: c["equity"])["date"] if curve else None,
            "first_equity_skip": stopped, "equity_skipped_days": skipped,
            "curve": curve}


CSV_COLS = ["date", "status", "kind", "reason", "spot_945", "body", "settle", "settle_src",
            "ibkr_close", "mid_credit",
            "net_credit", "fill_short_call", "fill_short_put", "fill_long_call",
            "fill_long_put", "stop_call", "stop_call_time", "stop_call_fill", "stop_put",
            "stop_put_time", "stop_put_fill", "exit_short_call", "exit_short_put",
            "exit_long_call", "exit_long_put", "fees", "pnl_gross", "pnl", "entry_carried",
            "close_et", "half_day"]


def write_csv(rows: list[dict], path: Path) -> None:
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLS)
        w.writeheader()
        for r in rows:
            o = {c: r.get(c, "") for c in CSV_COLS}
            for role in ROLES:
                o[f"fill_{role}"] = (r.get("fills") or {}).get(role, "")
                o[f"exit_{role}"] = (r.get("exits") or {}).get(role, "")
            for side, role in (("call", "short_call"), ("put", "short_put")):
                st = (r.get("stops") or {}).get(role)
                o[f"stop_{side}_time"] = st["time"] if st else ""
                o[f"stop_{side}_fill"] = st["fill"] if st else ""
            o["entry_carried"] = ",".join(k for k, v in (r.get("entry_src") or {}).items()
                                          if v and v.startswith("carried"))
            w.writerow(o)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--width", type=float, action="append")
    ap.add_argument("--fee", type=float, action="append",
                    help="$ per contract per executed fill (default 0.10 and 1.00)")
    ap.add_argument("--carry-minutes", type=int, default=0)
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--stop-bars", type=int, default=5, choices=[1, 5],
                    help="bar size for the stop test (entry always from the 09:45 print)")
    ap.add_argument("--start-equity", type=float, default=START_EQUITY,
                    help="the compounding account's starting equity (default $3,000)")
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--out", type=Path, default=OUT / "results")
    a = ap.parse_args()
    widths = a.width or [0.0, 0.05, 0.10]
    fees = a.fee or [0.55, 1.00]
    spot = {d: v for d, v in load_spot().items()
            if (not a.since or d >= a.since) and (not a.until or d <= a.until)}
    days = prepare(spot, a.carry_minutes)
    a.out.mkdir(parents=True, exist_ok=True)
    res = {"basis": "IBKR XSP 5-min index bars + Alpaca XSP 0DTE 5-min option trade bars; "
                    "prints treated as mid with a flat modeled bid/ask width per leg",
           "rules": {"entry": "09:45 ET", "body": "nearest $1 strike to XSP 09:45 spot (x.50 up)",
                     "wings": WING, "stop": f"{STOP_MULT}x short entry fill on the ask",
                     "exit": "hold to the cash settlement at the session close (13:00 on a half day) at intrinsic vs XSP close",
                     "min_minutes_to_close": MIN_MINUTES, "multiplier": MULT},
           "options": {"carry_minutes": a.carry_minutes, "confirm": a.confirm,
                       "stop_bars_minutes": a.stop_bars},
           "first_day": min(spot), "last_day": max(spot), "by_width": {}}
    for w in widths:
        for fee in fees:
            rows = [simulate(d, w, fee, a.confirm, a.stop_bars) for d in days]
            tag = f"w{w:.2f}_fee{fee:.2f}"
            agg = aggregate(rows)
            eq = equity_curve(rows, start=a.start_equity)
            res["by_width"][tag] = {"width": w, "fee_per_contract": fee, "aggregate": agg,
                                    "equity_5k": {k: v for k, v in eq.items() if k != "curve"}}
            write_csv(rows, a.out / f"days_{tag}.csv")
            (a.out / f"equity_{tag}.json").write_text(json.dumps(eq["curve"]))
            print(f"{tag}: traded {agg['traded']} pnl {agg['total_pnl']:+.2f} win "
                  f"{agg['win_rate']} dd {agg['max_drawdown']} gaps {agg['data_gap_skips']} "
                  f"stops C {agg['stop_hit_rate'].get('short_call')} P "
                  f"{agg['stop_hit_rate'].get('short_put')} | 5k->{eq['end']}", flush=True)
    (a.out / "results.json").write_text(json.dumps(res, indent=1, default=str))
    print("wrote", a.out / "results.json")


if __name__ == "__main__":
    main()
