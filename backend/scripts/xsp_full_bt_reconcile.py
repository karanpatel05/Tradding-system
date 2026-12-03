"""Day-by-day reconciliation of the full XSP backtest with the earlier replays
(data_cache/xsp_bt_alpaca/results_5m.json: Alpaca prints, SPY-scaled spot, live runner;
data_cache/xsp_bt/results_5m.json: Tastytrade). Writes reconcile.json next to --run.

    cd backend && ../.venv/bin/python -m scripts.xsp_full_bt_reconcile --run data_cache/xsp_full_bt/carry15
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path

OLD = Path("/Users/karanpatel/Tradding-system/backend/data_cache")


def _new(run: Path, tag: str) -> dict:
    with open(run / f"days_{tag}.csv") as f:
        return {r["date"]: r for r in csv.DictReader(f)}


def compare(new: dict, old_rows: list[dict]) -> dict:
    old = {r["date"]: r for r in old_rows}
    both = sorted(d for d in old if d in new and old[d]["status"] in ("settled", "closed")
                  and new[d]["status"] == "traded")
    only_old = sorted(d for d in old if old[d]["status"] in ("settled", "closed")
                      and new.get(d, {}).get("status") != "traded")
    only_new = sorted(d for d in new if new[d]["status"] == "traded"
                      and old.get(d, {}).get("status") not in ("settled", "closed")
                      and old.get(d) is not None)
    diffs, body_diff, settle_d, credit_d, stop_mismatch = [], 0, [], [], 0
    attrib = {"same_body_same_stops": 0.0, "same_body_diff_stops": 0.0, "diff_body": 0.0}
    for d in both:
        n, o = new[d], old[d]
        dp = float(n["pnl"]) - float(o["pnl"])
        diffs.append(dp)
        nb, ob = float(n["body"]), float(o["body"])
        if nb != ob:
            body_diff += 1
            attrib["diff_body"] += dp
        else:
            ns = {s for s, f in (("short_call", n["stop_call"]), ("short_put", n["stop_put"])) if f == "1"}
            same = ns == set(o["stops"])
            stop_mismatch += not same
            attrib["same_body_same_stops" if same else "same_body_diff_stops"] += dp
        if o.get("settlement") is not None:
            settle_d.append(float(n["settle"]) - float(o["settlement"]))
        if o.get("net_credit") is not None and nb == ob:
            credit_d.append(float(n["net_credit"]) - float(o["net_credit"]))
    med = lambda xs: round(statistics.median(xs), 4) if xs else None  # noqa: E731
    return {
        "days_both_traded": len(both), "only_old_traded": len(only_old),
        "only_new_traded": len(only_new),
        "pnl_new_on_common_days": round(sum(float(new[d]["pnl"]) for d in both), 2),
        "pnl_old_on_common_days": round(sum(float(old[d]["pnl"]) for d in both), 2),
        "pnl_old_only_days": round(sum(float(old[d]["pnl"]) for d in only_old), 2),
        "pnl_new_only_days": round(sum(float(new[d]["pnl"]) for d in only_new), 2),
        "body_differs_days": body_diff,
        "stops_differ_days_same_body": stop_mismatch,
        "pnl_diff_attribution": {k: round(v, 2) for k, v in attrib.items()},
        "settle_new_minus_old": {"median": med(settle_d),
                                 "mean_abs": round(statistics.mean(abs(x) for x in settle_d), 4)
                                 if settle_d else None,
                                 "max_abs": round(max((abs(x) for x in settle_d), default=0), 4)},
        "net_credit_new_minus_old_same_body": {"median": med(credit_d),
                                               "mean": round(statistics.mean(credit_d), 4)
                                               if credit_d else None},
        "only_old_examples": only_old[:8], "only_new_examples": only_new[:8],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", type=Path, required=True)
    a = ap.parse_args()
    out = {}
    alp = json.loads((OLD / "xsp_bt_alpaca" / "results_5m.json").read_text())
    for w in ("0.05", "0.1"):
        tag = f"w{float(w):.2f}_fee1.00"          # the earlier replay charged $1/contract
        new = _new(a.run, tag)
        old_rows = alp["by_width"][w]["sessions"]
        out[f"alpaca_replay_w{w}"] = {
            "old_total": alp["by_width"][w]["aggregate"]["total_pnl"],
            "old_traded": alp["by_width"][w]["aggregate"]["traded"],
            "new_total_same_window": round(sum(float(r["pnl"]) for d, r in new.items()
                                               if r["status"] == "traded"
                                               and alp["days"][0] <= d <= alp["days"][-1]), 2),
            **compare(new, old_rows)}
    tt = json.loads((OLD / "xsp_bt" / "results_5m.json").read_text())
    for w, v in tt["by_width"].items():
        tag = f"w{float(w):.2f}_fee1.00"
        if not (a.run / f"days_{tag}.csv").exists():
            continue
        out[f"tastytrade_replay_w{w}"] = {"old_total": v["aggregate"]["total_pnl"],
                                          "old_traded": v["aggregate"]["traded"],
                                          **compare(_new(a.run, tag), v["sessions"])}
    (a.run / "reconcile.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
