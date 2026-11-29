import assert from "node:assert/strict";
import test from "node:test";
import { backtestPnlMonths, backtestPnlYears } from "./backtestPnlMonths.js";

test("groups net daily results across year boundaries at source precision", () => {
  const months = backtestPnlMonths({
    start: "2024-12-30", end: "2025-01-06",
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
    { date: "2025-01-06", status: "traded", pnl: 0 },
    { date: "2025-01-03", status: "traded", pnl: 1.000456 },
    { date: "2025-01-02", status: "traded", pnl: -0.000123 },
  ]);
});

test("keeps skips, missing entries, and unresolved exits distinct and counts a date once", () => {
  const months = backtestPnlMonths({
    start: "2025-01-30", end: "2025-02-04",
    sessions: [{ date: "2025-02-04", pnl: -3 }],
    missing_dates: ["2025-01-30", "2025-01-30", "2025-02-04"],
    skipped_dates: ["2025-01-31"],
    unresolved_dates: ["2025-02-03"],
  });
  assert.deepEqual(months, [
    { month: "2025-02", netPnl: null, trades: 1, days: [
      { date: "2025-02-04", status: "traded", pnl: -3 },
      { date: "2025-02-03", status: "unresolved", pnl: null },
    ] },
    { month: "2025-01", netPnl: 0, trades: 0, days: [
      { date: "2025-01-31", status: "skipped", pnl: null },
      { date: "2025-01-30", status: "missing", pnl: null },
    ] },
  ]);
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
    { year: 2025, netPnl: 0.005, trades: 2 },
    { year: 2024, netPnl: -2.008, trades: 2 },
  ]);
});

test("an unresolved exit affects only its year and years without trades remain visible", () => {
  const years = backtestPnlYears({
    start: "2022-02-01", end: "2025-01-03",
    sessions: [{ date: "2024-10-01", pnl: 55 }, { date: "2025-01-03", pnl: 0 }],
    skipped_dates: ["2022-03-04"], missing_dates: ["2022-03-07"],
    unresolved_dates: ["2024-11-27"],
  });
  assert.deepEqual(years, [
    { year: 2025, netPnl: 0, trades: 1 },
    { year: 2024, netPnl: null, trades: 1 },
    { year: 2023, netPnl: 0, trades: 0 },
    { year: 2022, netPnl: 0, trades: 0 },
  ]);
});
