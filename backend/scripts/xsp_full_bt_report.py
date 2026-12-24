"""Build the page-ready summary.json and the readable report from the backtest runs.

    cd backend && ../.venv/bin/python -m scripts.xsp_full_bt_report [--dest DIR]
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from scripts.xsp_full_bt_data import OUT

HEAD = ("carry15_1m", "w0.05_fee0.55")
GRID = (("carry15_1m", "≤15 min carry, 1-min stops"), ("carry15", "≤15 min carry, 5-min stops"),
        ("strict_1m", "09:45 trade only, 1-min stops"))
REPORT = Path(__file__).resolve().parents[2] / "docs" / "research" / "xsp-iron-fly-full-backtest.md"
FEES_NOTE = ("Alpaca Brokerage Fee Schedule (revised 2026-11-17): $0 commission, $0.50 "
             "index-option fee, ORF $0.015, OCC $0.025, Cboe XSP $0 under 10 contracts "
             "($0.07 from 10), CAT and SEC fees under a cent: about $0.55 per contract per fill.")


def _atomic_write(path: Path, text: str) -> None:
    """Write next to the target, fsync, then rename over it: the served files are never
    seen half-written (the app re-reads them when their mtime/size changes)."""
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp",
                                     encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    os.replace(tmp, path)


def _money(x) -> str:
    return "—" if x is None else (f"+${x:,.0f}" if x >= 0 else f"−${-x:,.0f}")


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


ROLE_META = {"short_call": ("sell", "C", 0), "long_call": ("buy", "C", 10),
             "short_put": ("sell", "P", 0), "long_put": ("buy", "P", -10)}


def _reason(raw: str) -> str:
    """The skip reason in words for the day row."""
    if raw.startswith("no Alpaca option data"):
        return "No Alpaca option data"
    if raw.startswith("no usable entry print for "):
        legs = raw.removeprefix("no usable entry print for ").replace("_", " ")
        return f"No trade within 15 min of 09:45 for {legs}"
    if raw.startswith("early close"):
        return "Early close " + raw.split()[2] + " ET"
    if raw.startswith("implausible mid credit"):
        return "Implausible entry credit " + raw.split()[-1].replace("-", "−")
    return raw[:1].upper() + raw[1:]


def trades_by_day(traded: list[dict]) -> dict:
    """Per traded day, the four legs in the SPY report's trade shape."""
    out = {}
    for d in traded:
        k = float(d["body"])
        carried = set(filter(None, d["entry_carried"].split(",")))
        legs = []
        for role, (action, right, off) in ROLE_META.items():
            entry, exit_ = float(d[f"fill_{role}"]), float(d[f"exit_{role}"])
            side = "call" if right == "C" else "put"
            stopped = role.startswith("short") and d[f"stop_{side}"] == "1"
            sign = 1 if action == "sell" else -1
            legs.append({"role": role, "action": action, "right": right, "strike": k + off,
                         "qty": 1, "entry": entry, "exit": exit_,
                         "exit_method": "stop" if stopped else "expiry",
                         "exit_time": (d[f"stop_{side}_time"] if stopped
                                       else d.get("close_et") or "16:00"),
                         "entry_source": "market", "entry_print_carried": role in carried,
                         "pnl": round(sign * (entry - exit_) * 100, 2)})
        out[d["date"]] = {"spot_entry": float(d["spot_945"]), "spot_close": float(d["settle"]),
                          "settle_src": d["settle_src"], "body": k,
                          "net_credit": float(d["net_credit"]),
                          "gross_pnl": float(d["pnl_gross"]), "fees": float(d["fees"]),
                          "net_pnl": float(d["pnl"]), "legs": legs}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", type=Path, default=REPORT,
                    help="where the readable report is written (the daily refresh writes it "
                         "next to summary.json, never into a code checkout)")
    ap.add_argument("--dest", type=Path, default=OUT,
                    help="where summary.json and the per-day CSV are published")
    a = ap.parse_args()
    runs = {v: json.loads((OUT / v / "results.json").read_text()) for v in (
        "carry15_1m", "carry15", "strict_1m", "carry15_1m_confirm", "carry15_confirm")}
    head = runs[HEAD[0]]["by_width"][HEAD[1]]
    agg, eq5 = head["aggregate"], head["equity_5k"]
    rec = json.loads((OUT / "carry15" / "reconcile.json").read_text())
    curve = json.loads((OUT / HEAD[0] / f"equity_{HEAD[1]}.json").read_text())
    src_csv = OUT / HEAD[0] / f"days_{HEAD[1]}.csv"
    with open(src_csv) as f:
        days = list(csv.DictReader(f))
    traded = [d for d in days if d["status"] == "traded"]
    cum, per_fly = 0.0, []
    for d in traded:
        cum += float(d["pnl"])
        per_fly.append({"date": d["date"], "pnl": float(d["pnl"]), "cum": round(cum, 2)})
    hours = {"short_call": Counter(), "short_put": Counter()}
    for d in traded:
        for side, role in (("call", "short_call"), ("put", "short_put")):
            if d[f"stop_{side}_time"]:
                hh = int(d[f"stop_{side}_time"][:2])
                hours[role]["09:45–10:00" if hh == 9 else f"{hh:02d}:00–{hh + 1:02d}:00"] += 1
    settle_src = Counter(d["settle_src"] for d in traded)
    summary_half_days = sum(1 for d in traded if d.get("half_day") in ("True", "1", True))
    matrix = []
    for v, label in GRID:
        for tag, x in runs[v]["by_width"].items():
            ag, e = x["aggregate"], x["equity_5k"]
            matrix.append({"run": v, "label": label, "width": x["width"],
                           "fee_per_contract": x["fee_per_contract"],
                           "headline": (v, tag) == HEAD, "traded": ag["traded"],
                           "total_pnl": ag["total_pnl"], "avg_pnl": ag["avg_pnl"],
                           "win_rate": ag["win_rate"], "profit_factor": ag["profit_factor"],
                           "max_drawdown": ag["max_drawdown"], "stop_hit_rate": ag["stop_hit_rate"],
                           "equity_5k_end": e["end"], "equity_5k_min": e["min_equity"],
                           "equity_skipped_days": e["equity_skipped_days"]})
    c1 = runs["carry15_1m_confirm"]["by_width"]["w0.05_fee0.55"]["aggregate"]
    c5 = runs["carry15_confirm"]["by_width"]["w0.05_fee0.55"]["aggregate"]
    a.dest.mkdir(parents=True, exist_ok=True)
    pub_csv = a.dest / "xsp_full_backtest_days.csv"
    if pub_csv.resolve() != src_csv.resolve():
        _atomic_write(pub_csv, src_csv.read_text())
    pub_trades = a.dest / "xsp_full_backtest_trades.json"
    _atomic_write(pub_trades, json.dumps(trades_by_day(traded)))
    first_traded = traded[0]["date"] if traded else None
    summary = {
        "strategy": "xsp_iron_fly", "kind": "full_backtest", "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "period": {"first": runs[HEAD[0]]["first_day"], "last": runs[HEAD[0]]["last_day"],
                   "first_traded": first_traded,
                   "last_traded": traded[-1]["date"] if traded else None},
        "basis": runs[HEAD[0]]["basis"], "rules": runs[HEAD[0]]["rules"],
        "fees_note": FEES_NOTE,
        "headline": {"run": HEAD[0], "entry": "first trade at/after 09:45, else a leg's last "
                     "trade from up to 15 min earlier", "stops": "1-minute bars",
                     "width": 0.05, "fee_per_contract": 0.55, **{k: agg[k] for k in (
                         "sessions", "traded", "data_gap_skips", "rule_skips", "total_pnl",
                         "avg_pnl", "median_pnl", "win_rate", "avg_win", "avg_loss",
                         "profit_factor", "best_day", "worst_day", "max_drawdown", "peak",
                         "trough", "stop_hit_rate", "stop_days", "avg_net_credit", "fees")},
                     "settlement_sources": dict(settle_src), "equity_5k": eq5,
                     "data_gap_share": round(agg["data_gap_skips"] / agg["sessions"], 4)},
        # Same key names as the SPY/QQQ daily reports (shared BacktestPnlTree).
        "missing_dates": [d["date"] for d in days if d["kind"] == "gap"],
        "skipped_dates": [d["date"] for d in days if d["kind"] == "rule"],
        "skip_reasons": {d["date"]: _reason(d["reason"]) for d in days if d["kind"] in ("gap", "rule")},
        "per_year": {y: v for y, v in agg["per_year"].items() if v["traded"]},
        # Same test and fees as the headline, one per spread (for a grouped per-year chart).
        "per_year_by_spread": {f"{x['width']:.2f}": {y: {k: v[k] for k in ("traded", "pnl",
                                                                          "win_rate")}
                                                      for y, v in x["aggregate"]["per_year"].items()
                                                      if v["traded"]}
                               for tag, x in runs[HEAD[0]]["by_width"].items()
                               if x["fee_per_contract"] == 0.55},
        "worst_days": agg["worst_days"],
        "data_gaps": {"total": agg["data_gap_skips"], "reasons": agg["data_gap_reasons"],
                      "missing_legs": agg["data_gap_missing_legs"]},
        "rule_skips": {"total": agg["rule_skips"], "reasons": agg["rule_skip_reasons"]},
        "stop_hours": {r: dict(sorted(c.items())) for r, c in hours.items()},
        "matrix": matrix,
        "upper_bounds": {
            "next_minute_confirmation": {k: c1[k] for k in ("traded", "total_pnl", "win_rate",
                                                            "max_drawdown")},
            "five_minute_confirmation": {k: c5[k] for k in ("traded", "total_pnl", "win_rate",
                                                            "max_drawdown")}},
        "reconciliation": rec,
        "per_fly_cumulative": per_fly, "equity_curve_5k": curve,
        "files": {"days_csv": pub_csv.name, "trades_json": pub_trades.name,
                  "report": "report.md"},
    }
    _atomic_write(a.dest / "summary.json", json.dumps(summary, indent=1))

    m = {(r["run"], r["width"], r["fee_per_contract"]): r for r in matrix}
    py = agg["per_year"]
    L = []
    w = L.append
    w("# XSP 0DTE iron fly: full backtest on Alpaca option data")
    w("")
    w(f"Period: {summary['period']['first']} to {summary['period']['last']} "
      f"({agg['sessions']} trading days in your XSP file). Generated "
      f"{summary['generated_at'][:10]}.")
    w("")
    w("## Bottom line")
    w("")
    w(f"- **About breakeven at realistic costs.** With a $0.05 bid/ask spread per leg, "
      f"Alpaca's fees (~$0.55 per contract) and stops tested on 1-minute bars, 1 fly made "
      f"{_money(agg['total_pnl'])} over {agg['traded']} traded days "
      f"({'+' if agg['avg_pnl'] >= 0 else '−'}${abs(agg['avg_pnl']):.2f} a day), win rate {_pct(agg['win_rate'])}, max drawdown "
      f"{_money(agg['max_drawdown'])}.")
    w(f"- **How a stop is detected moves the result as much as the spread does.** At the same "
      f"$0.05 spread and fees, the answer ranges from {_money(agg['total_pnl'])} (1-minute "
      f"bars, stop on the first touch, the closest match to the live 1-second check) to "
      f"{_money(c1['total_pnl'])} if the touch must hold into the next minute, and "
      f"{_money(m[('carry15', 0.05, 0.55)]['total_pnl'])} on 5-minute bars. The 5-minute "
      "version misses jumps between minutes and fills them too kindly.")
    w(f"- **Spread is the other swing.** 1-minute stops, $0.55 fees: "
      f"{_money(m[('carry15_1m', 0.0, 0.55)]['total_pnl'])} at $0.00, "
      f"{_money(m[('carry15_1m', 0.05, 0.55)]['total_pnl'])} at $0.05, "
      f"{_money(m[('carry15_1m', 0.1, 0.55)]['total_pnl'])} at $0.10.")
    skip_eq = next((c["equity"] for c in curve if c.get("skipped")), None)
    start_eq = eq5.get("start") or 0
    per = eq5.get("per") or 5000.0       # older summaries carry no "per": they used $5,000
    if skip_eq is not None:
        w(f"- **A ${start_eq:,.0f} account wouldn't have survived.** Sized at 1 fly per "
          f"${per:,.0f} (at least 1 while equity covers the day's max loss), it was down to "
          f"${skip_eq:,.0f} by {eq5['first_equity_skip']}, the first day it couldn't cover "
          f"a fly. Its low was ${eq5['min_equity']:,.0f} on {eq5['min_equity_date']}. It "
          f"sat out {eq5['equity_skipped_days']} days in all and ended at "
          f"${eq5['end']:,.0f}.")
    else:
        w(f"- **A ${start_eq:,.0f} account** sized at 1 fly per ${per:,.0f} (at least 1 while "
          f"equity covers the day's max loss) never had to sit a day out. Its low was "
          f"${eq5['min_equity']:,.0f} on {eq5['min_equity_date']}; it ended at "
          f"${eq5['end']:,.0f}.")
    w(f"- **By year (headline):** " + "; ".join(
        f"{y} {_money(v['pnl'])} on {v['traded']} days" for y, v in py.items() if v["traded"])
      + ". 2024 is the weak year; 2025 and 2026 were positive.")
    w(f"- **Stops fire almost every day:** short call on {_pct(agg['stop_hit_rate']['short_call'])} "
      f"of days, short put on {_pct(agg['stop_hit_rate']['short_put'])}; only "
      f"{agg['stop_days']['none']} days had no stop, {agg['stop_days']['both']} had both.")
    w("")
    w("## How it was tested")
    w("")
    w("- **Underlying:** your IBKR XSP 5-minute file. Its timestamps are US/Central (first "
      "bar 08:30 = 09:30 ET, last bar 14:55 = 15:55 ET), converted to ET.")
    w("- **Entry 09:45 ET:** spot = the open of the 09:45 ET bar. Body = nearest $1 strike "
      "(x.50 rounds up). Sell the body call and put; buy the call 10 above and the put 10 below.")
    w("- **Option prices:** Alpaca XSP 0DTE **trade** bars (5-minute for entry, 1-minute for "
      "stops). Trades aren't quotes, so each print is treated as the mid with a flat bid/ask "
      "width per leg (bid = print − width/2, ask = print + width/2).")
    w("- **Entry fill:** the combo fills at the natural (shorts at the bid, wings at the ask), "
      "where the live mid-start, $0.05-step ladder ends up at these widths. Entry print = "
      "the first trade at or after 09:45, or a leg's last trade from up to 15 minutes earlier "
      "when it didn't trade between 09:45 and 09:50.")
    w("- **Stops:** 1.5× each short's entry fill, on the ask. Checked only on bars where that "
      "short traded (no fresh data, no stop). A stop fires when a bar's high + width/2 "
      "reaches the level and fills at the level, or at the bar's open + width/2 when it "
      "opens through (a gap). Wings are never stopped; no profit target.")
    w(f"- **Exit:** everything else is cash-settled at intrinsic against the official XSP "
      f"settlement (SPX close / 10) on {settle_src.get('official SPX/10', 0)} days, or the "
      f"IBKR close of the bar 5 minutes before the session close (15:55, or 12:55 on a "
      f"half day) on the {settle_src.get('IBKR settle-bar close', 0) + settle_src.get('IBKR 15:55 close', 0)} "
      "recent days without it.")
    w(f"- **Every trading day trades, half days included** (ADR-0027): the session's own "
      f"close comes from the shared NYSE calendar (13:00 on a half day; "
      f"{summary_half_days} half days traded), stops are watched until that close, and the "
      "live rules apply (at least 60 minutes from 09:45 to the close, the entry before "
      "min(15:00, close − 30 min)).")
    w("- **Skips:** an implausible entry credit is a rule skip. Days without option data, or "
      "without a usable entry print for any leg, are data gaps.")
    w(f"- **Fees:** {FEES_NOTE} Charged on the 4 entry legs and each stop close; cash "
      "settlement is free. The $1.00 rows match the earlier replays.")
    w("")
    w("## Results grid (1 fly)")
    w("")
    w("| Test | Spread/leg | Fee/contract | Days | Total P&L | Avg/day | Win rate | Profit factor | Max DD | Account ends at |")
    w("|---|---|---|---|---|---|---|---|---|---|")
    for r in matrix:
        star = "**" if r["headline"] else ""
        w(f"| {star}{r['label']}{star} | ${r['width']:.2f} | ${r['fee_per_contract']:.2f} | "
          f"{r['traded']} | {star}{_money(r['total_pnl'])}{star} | {_money(r['avg_pnl'])} | "
          f"{_pct(r['win_rate'])} | {r['profit_factor'] or '—'} | {_money(r['max_drawdown'])} | "
          f"${r['equity_5k_end']:,.0f} |")
    w("")
    w(f"Optimistic bounds ($0.05, $0.55 fees): requiring the touch to hold into the next "
      f"minute gives {_money(c1['total_pnl'])}; into the next 5-minute bar gives "
      f"{_money(c5['total_pnl'])}. The live stop confirms within about a second, so the "
      "headline uses the first touch.")
    w("")
    w("## By year (headline)")
    w("")
    w("| Year | Days in file | Traded | P&L | Avg/day | Win rate | Call stop rate | Put stop rate | Max DD |")
    w("|---|---|---|---|---|---|---|---|---|")
    for y, v in py.items():
        w(f"| {y} | {v['sessions']} | {v['traded']} | {_money(v['pnl'])} | {_money(v['avg_pnl'])} | "
          f"{_pct(v['win_rate'])} | {_pct(v['stop_call_rate'])} | {_pct(v['stop_put_rate'])} | "
          f"{_money(v['max_drawdown'])} |")
    w(f"| **Total** | {agg['sessions']} | {agg['traded']} | **{_money(agg['total_pnl'])}** | "
      f"{_money(agg['avg_pnl'])} | {_pct(agg['win_rate'])} | "
      f"{_pct(agg['stop_hit_rate']['short_call'])} | {_pct(agg['stop_hit_rate']['short_put'])} | "
      f"{_money(agg['max_drawdown'])} |")
    w("")
    w(f"Average win {_money(agg['avg_win'])}, average loss {_money(agg['avg_loss'])}, best day "
      f"{_money(agg['best_day'])}, median day {_money(agg['median_pnl'])}. Average entry "
      f"credit ${agg['avg_net_credit']:.2f} on 10-point wings. 2023 has no option data.")
    w("")
    w("## Stops by hour (headline)")
    w("")
    w("| Hour (ET) | Short call stops | Short put stops |")
    w("|---|---|---|")
    for h in sorted(set(hours["short_call"]) | set(hours["short_put"])):
        w(f"| {h} | {hours['short_call'].get(h, 0)} | {hours['short_put'].get(h, 0)} |")
    w("")
    w("## Worst days (headline)")
    w("")
    w("| Date | P&L | Body | Settlement | Entry credit | Stops |")
    w("|---|---|---|---|---|---|")
    for d in agg["worst_days"]:
        w(f"| {d['date']} | {_money(d['pnl'])} | {d['body']} | {d['settle']:.2f} | "
          f"${d['net_credit']:.2f} | {', '.join(s.replace('short_', '') for s in d['stops']) or 'none'} |")
    w("")
    w("The worst days are whipsaws: one short stops on the first move, then the other stops on "
      "the reversal. With stops, a day can lose more than the fly's nominal maximum loss.")
    w("")
    w("## Skipped days")
    w("")
    g = agg["data_gap_reasons"]
    w(f"- **Data gaps: {agg['data_gap_skips']}.** "
      f"{g.get('no Alpaca option data for the day', 0)} days have no Alpaca XSP option data "
      "(its history starts in March 2024). "
      f"{g.get('no usable entry print', 0)} days had a leg with no trade within 15 minutes of "
      "09:45, mostly the call wing (" + ", ".join(
          f"{k.replace('_', ' ')} {v}" for k, v in agg["data_gap_missing_legs"].items()) + ").")
    w(f"- **Rule skips: {agg['rule_skips']}.** " + ", ".join(
        f"{k} ({v})" for k, v in agg["rule_skip_reasons"].items()) + ".")
    w(f"- Requiring a trade between 09:45 and 09:50 for every leg leaves "
      f"{m[('strict_1m', 0.05, 0.55)]['traded']} days ({_money(m[('strict_1m', 0.05, 0.55)]['total_pnl'])} "
      "at $0.05 / $0.55); see the grid.")
    w("")
    w("## Reconciliation with the earlier replays")
    w("")
    a5, a10 = rec["alpaca_replay_w0.05"], rec["alpaca_replay_w0.1"]
    w("Compared like for like: 5-minute stops and $1.00 fees, as the earlier replays used.")
    w("")
    w(f"- **Earlier Alpaca replay** (2024-03-07 to 2026-11-20): {_money(a5['old_total'])} at "
      f"$0.05 and {_money(a10['old_total'])} at $0.10. This backtest on the same window: "
      f"{_money(a5['new_total_same_window'])} and {_money(a10['new_total_same_window'])}. "
      f"{a5['days_both_traded']} days traded in both.")
    w(f"  - The earlier replay picked strikes from SPY scaled to XSP; this one uses the real "
      f"XSP spot. The body differs on {a5['body_differs_days']} days "
      f"({_money(a5['pnl_diff_attribution']['diff_body'])} of the difference at $0.05).")
    w(f"  - {a5['only_old_traded']} days the earlier replay traded are data gaps here: it "
      "carried a leg's last trade forward with no time limit, this backtest allows 15 minutes "
      f"(those days were {_money(a5['pnl_old_only_days'])} in the earlier replay).")
    w(f"  - On days with the same body, stops differ on {a5['stops_differ_days_same_body']} days "
      "(the earlier replay walked prices through each bar; this one tests the bar high).")
    w("  - Settlement and entry credits on the same strikes match.")
    t5 = rec.get("tastytrade_replay_w0.05")
    if t5:
        w(f"- **Earlier Tastytrade replay** ({t5['old_traded']} days, $0.05): "
          f"{_money(t5['old_total'])} there vs {_money(t5['pnl_new_on_common_days'])} here; "
          f"the difference comes from {t5['stops_differ_days_same_body']} days with different stops.")
    w(f"- **Why the headline is lower than both:** 1-minute stop bars ("
      f"{_money(m[('carry15', 0.05, 1.0)]['total_pnl'])} → "
      f"{_money(m[('carry15_1m', 0.05, 1.0)]['total_pnl'])} at $0.05 / $1.00 over the full "
      "period).")
    w("")
    w("## Limits of this test")
    w("")
    w("- **Trades, not quotes.** The spread is modeled, not observed. Adding half the width to "
      "a high print that was itself at the ask overstates the ask, so stops may be slightly "
      "too frequent and the spread rows too harsh.")
    w("- **Bars, not ticks.** The live stop confirms within about 1 second; a 1-minute high "
      "stands in for that. A stop fill at the level assumes the ask could be bought there.")
    w("- **Stale prints.** The headline lets an entry print be up to 15 minutes old (the "
      "09:45-only rows don't).")
    w("- **No broker-side stop offset.** The stop is modeled at 1.5× (the PR #36 rule), not "
      "the SPY broker stop's $0.10-early trigger.")
    w("- **Fees** follow Alpaca's current schedule; the XSP exchange fee rises to $0.07 per "
      "contract at 10+ contracts.")
    w("")
    w("## Files")
    w("")
    w(f"- Per-day CSV (headline): `backend/data_cache/xsp_full_bt/{pub_csv.name}`")
    w("- Page summary (JSON): `backend/data_cache/xsp_full_bt/summary.json`")
    w("- All runs (each variant's per-day CSVs and equity curves): "
      "`backend/data_cache/xsp_full_bt/<run>/`")
    w("- Code: `backend/scripts/xsp_full_bt_data.py` (data), `xsp_full_bt.py` (backtest), "
      "`xsp_full_bt_reconcile.py`, `xsp_full_bt_report.py`.")
    a.md.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(a.md, "\n".join(L) + "\n")
    print("wrote", a.dest / "summary.json", pub_csv, "and", a.md)


if __name__ == "__main__":
    main()
