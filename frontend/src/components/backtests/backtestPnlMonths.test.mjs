import assert from "node:assert/strict";
import test from "node:test";
import { backtestPnlMonths, backtestPnlYears } from "./backtestPnlMonths.js";

test("groups net daily results across year boundaries at source precision", () => {
  const months = backtestPnlMonths({
    start: "2024-12-30", end: "2025-01-06", performance: { initial_equity: 1000 },
    sessions: [
      { date: "2025-01-02", pnl: -0.000123 },
      { date: "2024-12-31", pnl: 2.75 },
      { date: "2025-01-03", pnl: 1.000456 },
      { date: "2025-01-06", pnl: 0 },
    ],
    missing_dates: ["2024-12-30"],
  });
  assert.deepEqual(months.map(({ month, netPnl, trades }) => [month, netPnl, trades]), [
    ["2025-01", 1.000333, 3], ["2024-12", 2.75, 1],
  ]);
  assert.deepEqual(months[0].days, [
    { date: "2025-01-06", status: "traded", pnl: 0, returnPct: 0 },
    { date: "2025-01-03", status: "traded", pnl: 1.000456, returnPct: 0.1000456 },
    { date: "2025-01-02", status: "traded", pnl: -0.000123, returnPct: -0.0000123 },
  ]);
});

test("keeps skips, missing entries, and unresolved exits distinct and counts a date once", () => {
  const months = backtestPnlMonths({
    start: "2025-01-30", end: "2025-02-04", performance: { initial_equity: 5000 },
    sessions: [{ date: "2025-02-04", pnl: -3 }],
    missing_dates: ["2025-01-30", "2025-01-30", "2025-02-04"],
    skipped_dates: ["2025-01-31"],
    unresolved_dates: ["2025-02-03"],
  });
  assert.deepEqual(months, [
    { month: "2025-02", netPnl: null, trades: 1, wins: 0, winRatePct: 0, returnPct: null, days: [
      { date: "2025-02-04", status: "traded", pnl: -3, returnPct: -0.06 },
      { date: "2025-02-03", status: "unresolved", pnl: null, returnPct: null },
    ] },
    { month: "2025-01", netPnl: 0, trades: 0, wins: 0, winRatePct: null, returnPct: 0, days: [
      { date: "2025-01-31", status: "skipped", pnl: null, returnPct: null },
      { date: "2025-01-30", status: "missing", pnl: null, returnPct: null },
    ] },
  ]);
});

test("monthly win rate includes flat trades and return uses fixed initial equity across years", () => {
  const report = {
    start: "2024-12-01", end: "2025-02-10", performance: { initial_equity: 1000 },
    sessions: [
      { date: "2024-12-02", pnl: -100 }, { date: "2025-01-02", pnl: 99 },
      { date: "2025-01-03", pnl: -9 }, { date: "2025-01-06", pnl: 0 },
    ],
    skipped_dates: ["2025-01-07", "2025-02-03"], missing_dates: ["2025-01-08"],
  };
  assert.deepEqual(backtestPnlMonths(report).map(({ wins, winRatePct, returnPct }) =>
    [wins, winRatePct, returnPct]), [[0, null, 0], [1, 100 / 3, 9], [0, 0, -10]]);
});

test("later months still use initial equity after a total loss or an unresolved exit", () => {
  const report = {
    start: "2025-01-01", end: "2025-04-10", performance: { initial_equity: 100 },
    sessions: [
      { date: "2025-01-02", pnl: -100 }, { date: "2025-02-03", pnl: 50 },
      { date: "2025-03-03", pnl: 1 }, { date: "2025-04-01", pnl: 1 },
    ],
    unresolved_dates: ["2025-03-04"],
  };
  assert.deepEqual(backtestPnlMonths(report).map(({ returnPct, winRatePct }) =>
    [returnPct, winRatePct]), [[1, 100], [null, 100], [50, 100], [-100, 0]]);
});

test("daily, monthly and yearly returns require positive initial equity", () => {
  for (const initial_equity of [undefined, null, 0, -100]) {
    const report = { start: "2025-01-02", end: "2025-01-02", performance: { initial_equity },
      sessions: [{ date: "2025-01-02", pnl: 50 }] };
    const [month] = backtestPnlMonths(report);
    assert.equal(month.days[0].returnPct, null);
    assert.equal(month.returnPct, null);
    assert.equal(backtestPnlYears(report)[0].returnPct, null);
  }
});

test("yearly P&L uses exact net amounts across months and respects partial-year bounds", () => {
  const years = backtestPnlYears({
    start: "2024-02-01", end: "2025-02-04",
    sessions: [
      { date: "2024-01-31", pnl: 100 },
      { date: "2024-02-01", pnl: -1.004 },
      { date: "2024-12-31", pnl: -1.004 },
      { date: "2025-01-02", pnl: 0.000001 },
      { date: "2025-02-04", pnl: 0.004999 },
      { date: "2025-02-05", pnl: -100 },
    ],
  });
  assert.deepEqual(years, [
    { year: 2025, netPnl: 0.005, trades: 2, wins: 2, winRatePct: 100, returnPct: null, winningStreak: 2, losingStreak: 0 },
    { year: 2024, netPnl: -2.008, trades: 2, wins: 0, winRatePct: 0, returnPct: null, winningStreak: 0, losingStreak: 2 },
  ]);
});

test("an unresolved exit affects only its year and years without trades remain visible", () => {
  const years = backtestPnlYears({
    start: "2022-02-01", end: "2025-01-03", performance: { initial_equity: 100 },
    sessions: [{ date: "2024-10-01", pnl: 55 }, { date: "2025-01-03", pnl: 0 }],
    skipped_dates: ["2022-03-04"], missing_dates: ["2022-03-07"],
    unresolved_dates: ["2024-11-27"],
  });
  assert.deepEqual(years, [
    { year: 2025, netPnl: 0, trades: 1, wins: 0, winRatePct: 0, returnPct: 0, winningStreak: 0, losingStreak: 0 },
    { year: 2024, netPnl: null, trades: 1, wins: 1, winRatePct: 100, returnPct: null, winningStreak: null, losingStreak: null },
    { year: 2023, netPnl: 0, trades: 0, wins: 0, winRatePct: null, returnPct: 0, winningStreak: 0, losingStreak: 0 },
    { year: 2022, netPnl: 0, trades: 0, wins: 0, winRatePct: null, returnPct: 0, winningStreak: 0, losingStreak: 0 },
  ]);
});

test("yearly return uses fixed initial equity, win rate weights trades, and streaks span months", () => {
  const years = backtestPnlYears({
    start: "2024-12-01", end: "2025-02-28", performance: { initial_equity: 100 },
    sessions: [
      { date: "2024-12-31", pnl: 20 }, { date: "2025-01-30", pnl: 5 }, { date: "2025-01-31", pnl: 6 },
      { date: "2025-02-03", pnl: 1 }, { date: "2025-02-04", pnl: 0 }, { date: "2025-02-05", pnl: -3 },
      { date: "2025-02-07", pnl: -3 },
    ],
    skipped_dates: ["2025-02-06"],
  });
  assert.deepEqual(years[0], { year: 2025, trades: 6, wins: 3, winRatePct: 50, netPnl: 6, returnPct: 6, winningStreak: 3, losingStreak: 2 });
  assert.equal(years[1].winningStreak, 1);
  assert.equal(years[1].returnPct, 20);
});
