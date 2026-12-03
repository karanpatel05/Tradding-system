import assert from "node:assert/strict";
import test from "node:test";
import { curveRows, matrixPivot, stopsByHour, verdictFacts, yearBySpread } from "./fullBacktest.js";

const report = {
  headline: {
    total_pnl: 87, traded: 594, sessions: 752, width: 0.05, data_gap_skips: 150, data_gap_share: 0.1995,
    equity_5k: { start: 5000, end: 245.05, min_equity: 126.85, equity_skipped_days: 296, return_pct: -95.1 },
  },
  equity_curve_5k: [
    { date: "2024-03-07", flies: 1, pnl: 4.75, equity: 5004.75 },
    { date: "2024-11-29", flies: 1, pnl: -300, equity: 126.85 },
    { date: "2024-12-02", flies: 0, pnl: 0, equity: 126.85, skipped: true },
    { date: "2026-11-23", flies: 1, pnl: -148.25, equity: 245.05 },
  ],
  per_fly_cumulative: [{ date: "2024-03-07", pnl: 4.75, cum: 4.75 }, { date: "2024-03-08", pnl: -10, cum: -5.25 }],
};

test("verdict facts name one fly's result and the account's low and sit-out", () => {
  const f = verdictFacts(report);
  assert.equal(f.totalPnl, 87);
  assert.equal(f.traded, 594);
  assert.equal(f.accountLow, 126.85);
  assert.equal(f.accountLowWhen, "Nov 2024");
  assert.equal(f.sitOutDays, 296);
  assert.equal(f.gapShare, 0.1995);
  // The report's own date for the low wins over the curve when it has one.
  const dated = { ...report, headline: { ...report.headline, equity_5k: { ...report.headline.equity_5k, min_equity_date: "2025-03-04" } } };
  assert.equal(verdictFacts(dated).accountLowWhen, "Mar 2025");
  // account_5k (the compounding account) wins over headline.equity_5k; the one-fly
  // drawdown comes from the fixed-equity summary.
  const moved = { ...report, summary: { max_drawdown: -5408.7 },
    account_5k: { start: 5000, end: 245.05, min_equity: 126.85, min_equity_date: "2025-03-04", equity_skipped_days: 296 } };
  const m = verdictFacts(moved);
  assert.equal(m.accountLowWhen, "Mar 2025");
  assert.equal(m.accountEnd, 245.05);
  assert.equal(m.flyMaxDrawdown, -5408.7);
});

test("year bars group each year's P&L by modeled spread", () => {
  const { spreads, rows } = yearBySpread({
    "0.05": { 2024: { pnl: -3850 }, 2025: { pnl: 2456 } },
    "0.00": { 2024: { pnl: -1632 }, 2025: { pnl: 4591 } },
    "0.10": { 2024: { pnl: -4522 } },
  });
  assert.deepEqual(spreads, ["0.00", "0.05", "0.10"]);
  assert.deepEqual(rows, [
    { year: "2024", "0.00": -1632, "0.05": -3850, "0.10": -4522 },
    { year: "2025", "0.00": 4591, "0.05": 2456, "0.10": null },
  ]);
});

test("matrix pivots to test label × spread for the chosen fee, headline fee by default", () => {
  const m = (label, width, fee, extra = {}) => ({ label, width, fee_per_contract: fee, total_pnl: width * 100 + fee, ...extra });
  const matrix = [
    m("carry", 0, 0.55), m("carry", 0.05, 0.55, { headline: true }), m("carry", 0.1, 0.55),
    m("carry", 0.05, 1), m("09:45 only", 0.05, 0.55),
  ];
  const p = matrixPivot(matrix);
  assert.equal(p.fee, 0.55);
  assert.deepEqual(p.fees, [0.55, 1]);
  assert.deepEqual(p.spreads, ["0.00", "0.05", "0.10"]);
  assert.deepEqual(p.rows.map((r) => r.label), ["carry", "09:45 only"]);
  assert.equal(p.rows[0].cells[1].headline, true);
  assert.equal(p.rows[1].cells[0], null);
  assert.equal(matrixPivot(matrix, 1).rows[0].cells[1].fee_per_contract, 1);
});

test("curves: one fly from the cumulative series, the account with sit-out days untraded", () => {
  const fly = curveRows(report, "fly");
  assert.equal(fly.initialEquity, null);
  assert.deepEqual(fly.rows[1], { date: "2024-03-08", traded: true, cumulative: -5.25 });
  const acct = curveRows(report, "account");
  assert.equal(acct.initialEquity, 5000);
  assert.equal(acct.rows[2].traded, false);
  assert.ok(Math.abs(acct.rows[3].cumulative - (245.05 - 5000)) < 1e-9);
});

test("stops by hour line both shorts up by bucket", () => {
  const { rows, max } = stopsByHour({ short_call: { "09:45–10:00": 101, "10:00–11:00": 165 }, short_put: { "10:00–11:00": 90 } });
  assert.deepEqual(rows, [{ bucket: "09:45–10:00", call: 101, put: 0 }, { bucket: "10:00–11:00", call: 165, put: 90 }]);
  assert.equal(max, 165);
});
