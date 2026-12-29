import assert from "node:assert/strict";
import test from "node:test";

import { splitByApp } from "./appStrategies.js";
import { formatWeekday, moneySigned, tone } from "./comparisonData.js";
import { BEFORE, NO_BACKTEST, NO_DATA, NO_TRADE, NOT_YET, UNKNOWN, allDays, dailyResults, dayCounts, dayState } from "./daily.js";

// Made-up figures.
const S = (strategy, rows, more = {}) => {
  let sum = 0;
  return { strategy, name: strategy, underlying: "QQQ", equity: { dates: rows.map((r) => r[0]), values: rows.map((r) => (sum += r[1])) },
    checked_through: "2026-12-28", missing_days: [], ...more };
};
const A = S("a", [["2026-12-21", 0.1], ["2026-12-22", 0.2], ["2026-12-24", -1234.56], ["2026-12-28", 0]], { missing_days: ["2026-12-23"] });
const B = S("b", [["2026-12-22", 5], ["2026-12-23", 7.07]], { checked_through: "2026-12-24" });

test("a day's figure is the running total minus the one before, to the cent", () => {
  assert.deepEqual([...dailyResults(A)], [["2026-12-21", 0.1], ["2026-12-22", 0.2], ["2026-12-24", -1234.56], ["2026-12-28", 0]]);
  // Long running totals carry floating-point dust; none of it may show.
  const many = Array.from({ length: 700 }, (_, i) => [`d${String(i).padStart(3, "0")}`, (((i * 37) % 900) - 400) / 100]);
  assert.deepEqual([...dailyResults(S("m", many)).values()], many.map((r) => r[1]));
  assert.equal(dailyResults({}).size, 0);
});

test("a day without a result says why, and is never $0", () => {
  const why = (s, d) => dayState(s, dailyResults(s), d).why;
  assert.equal(why(A, "2026-12-23"), NO_DATA);
  assert.equal(why(B, "2026-12-21"), BEFORE);
  assert.equal(why(B, "2026-12-24"), NO_TRADE);
  assert.equal(why(B, "2026-12-28"), NOT_YET);
  assert.equal(why({ ...B, missing_days: null }, "2026-12-24"), UNKNOWN, "its records can't tell a gap from no trade");
  assert.equal(why({ ...B, checked_through: null }, "2026-12-24"), UNKNOWN);
  assert.equal(dayState({ none: true }, undefined, "2026-12-24").why, NO_BACKTEST);
  // A real $0 is a result.
  assert.deepEqual(dayState(A, dailyResults(A), "2026-12-28"), { pnl: 0 });
  assert.deepEqual(dayCounts([{ pnl: 1 }, { pnl: -2 }, { pnl: 0 }, { why: NO_DATA }, { why: NO_TRADE }]), { up: 1, down: 1, flat: 1, none: 2 });
});

test("the list of days: newest first, each once, gaps included, no holidays", () => {
  assert.deepEqual(allDays([A, B]), ["2026-12-28", "2026-12-24", "2026-12-23", "2026-12-22", "2026-12-21"]);
  assert.deepEqual(allDays([]), []);
});

test("signed amounts and the weekday", () => {
  assert.deepEqual([12.5, -8, 0, -0.001, 1234.5, null].map(moneySigned), ["+$12.50", "−$8.00", "$0.00", "$0.00", "+$1,234.50", "—"]);
  assert.equal(tone(0), "");
  assert.equal(formatWeekday("2026-12-28"), "Mon, Dec 28, 2026");
});

test("the app's strategies come first, under the app's own names; a new one appears by itself", () => {
  const app = [
    { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", ready: true, universe: ["QQQ"] },
    { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", ready: true, universe: ["XSP"] },
    { key: "qqq_range_edge", name: "QQQ range-edge spread $1", ready: true, universe: ["QQQ"] },
    { key: "brand_new", name: "Brand new", ready: true, universe: ["SPY"] },
    { key: "strategy_2", name: "Strategy 2", ready: false }, { key: "old", name: "Old", ready: true, archived: true },
  ];
  const tests = [S("later_added", [], { name: "Later added" }), S("xsp_ironfly", [], { name: "XSP iron fly 10-pt" }), S("qqq_1w", [], { name: "QQQ first-hour spread $1" }),
    S("qqq_re_1w", [], { name: "QQQ range-edge spread $1" })];
  const { app: first, others } = splitByApp(tests, app);
  assert.deepEqual(first.map((s) => [s.label, s.backtest ?? null, Boolean(s.none)]), [
    ["QQQ First-Hour Credit Spread", "QQQ first-hour spread $1", false], ["XSP 0DTE Iron Fly", "XSP iron fly 10-pt", false],
    ["QQQ range-edge spread $1", "QQQ range-edge spread $1", false], ["Brand new", null, true]]);
  assert.deepEqual(first.map((s) => s.differs || null), [null, null, "On some days the app sells further out.", null]);
  assert.deepEqual(others.map((s) => s.label), ["Later added"]);
  assert.deepEqual(splitByApp([tests[2]], app, "QQQ").app.map((s) => [s.label, Boolean(s.none)]), [["QQQ First-Hour Credit Spread", false], ["QQQ range-edge spread $1", true]]);
  for (const unread of [null, undefined, []]) {
    const all = splitByApp(tests, unread);
    assert.deepEqual([all.app.length, all.others.length], [0, 4], "nothing is lost while the app's list isn't there");
  }
});
