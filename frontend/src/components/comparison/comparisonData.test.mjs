import assert from "node:assert/strict";
import test from "node:test";

import {
  COLUMNS, equityRows, filterComparison, formatDay, formatMonth, formatPublished, money, moneyAxis, moneyCents,
  nextSort, percent, ratio, ratioRows, shade, sortStrategies, timeAxis, tone, twoLines,
} from "./comparisonData.js";

const strategy = (key, underlying, stats, extra = {}) => ({
  strategy: key, name: key.toUpperCase(), underlying, fills: "gross", config: "c", note: "", flag: null,
  stats: { days: 2, total: 0, return_drawdown: 1, max_drawdown: -1, ...stats },
  months: {}, years: {}, equity: { dates: ["2024-01-19", "2026-12-21"], values: [1, 2] }, ...extra,
});
const A = strategy("a", "SPY", { total: 10, return_drawdown: 2 });
const B = strategy("b", "QQQ", { total: -5, return_drawdown: -0.5 });
const C = strategy("c", "QQQ", { total: 7, return_drawdown: null });

test("money, ratios and dates: rounded for display, a dash when missing, no −$0", () => {
  assert.deepEqual([1234.5, -1170.6, -0.4, 0, null, NaN].map(money), ["$1,235", "−$1,171", "$0", "$0", "—", "—"]);
  assert.deepEqual([-1.239, -0.001].map(moneyCents), ["−$1.24", "$0.00"]);
  assert.deepEqual([13.294, -0.5, null, Infinity].map(ratio), ["13.29", "−0.50", "—", "—"]);
  assert.equal(percent(73.937), "73.9%");
  assert.deepEqual([1, -1, 0, null].map(tone), ["pos", "neg", "", ""]);
  assert.equal(formatDay("2026-12-21"), "Dec 21, 2026");
  assert.equal(formatMonth("2024-06"), "Jun 2024");
  assert.match(formatPublished("2026-12-26T20:00:00+00:00"), /^Dec 26, 2026, 3:00 PM EST$/);
  assert.deepEqual([formatDay("x"), formatMonth(undefined), formatPublished("x")], ["—", "—", "—"]);
});

test("sorting: every column, both ways, with missing figures last", () => {
  const keys = (list) => list.map((s) => s.strategy).join("");
  assert.equal(keys(sortStrategies([A, B, C], "total", "descending")), "acb");
  assert.equal(keys(sortStrategies([A, B, C], "total", "ascending")), "bca");
  assert.equal(keys(sortStrategies([C, A, B], "return_drawdown", "descending")), "abc");
  assert.equal(keys(sortStrategies([C, A, B], "return_drawdown", "ascending")), "bac");
  assert.equal(keys(sortStrategies([C, B, A], "name", "ascending")), "abc");
  const input = [C, A];
  sortStrategies(input, "name", "ascending");
  assert.equal(keys(input), "ca", "the source is not reordered");
  for (const c of COLUMNS) assert.equal(sortStrategies([A, B, C], c.key, "ascending").length, 3);
});

test("pressing a header: same column turns around, a new one starts large or A to Z", () => {
  assert.deepEqual(nextSort({ key: "total", direction: "descending" }, "total"), { key: "total", direction: "ascending" });
  assert.deepEqual(nextSort({ key: "total", direction: "ascending" }, "sharpe"), { key: "sharpe", direction: "descending" });
  assert.deepEqual(nextSort({ key: "total", direction: "ascending" }, "fills"), { key: "fills", direction: "ascending" });
});

test("the filter picks the strategies and the server's totals for that underlying", () => {
  const data = { strategies: [A, B, C], groups: {
    All: { total: 12, months: { "2026-02": 5, "2026-01": 7 }, years: { 2026: 12 } },
    QQQ: { total: 2, months: { "2026-01": 2 }, years: { 2026: 2 } },
  } };
  const all = filterComparison(data, "All");
  assert.deepEqual([all.strategies.length, all.months, all.group.total], [3, ["2026-01", "2026-02"], 12]);
  const qqq = filterComparison(data, "QQQ");
  assert.deepEqual([qqq.strategies.map((s) => s.strategy), qqq.months, qqq.group.total], [["b", "c"], ["2026-01"], 2]);
  assert.deepEqual(filterComparison(null, "All").strategies, []);
});

test("bars: highest first, none without a ratio, and the flag travels with the bar", () => {
  const flagged = strategy("f", "SPY", { return_drawdown: 20 }, { flag: "Gross of half-spread" });
  assert.deepEqual(ratioRows([B, C, A, flagged]).map((r) => [r.name, r.flag]), [["F", "Gross of half-spread"], ["A", null], ["B", null]]);
});

test("a long name goes on two lines and keeps its ending", () => {
  assert.deepEqual(twoLines("QQQ first-hour spread $2", 18), ["QQQ first-hour", "spread $2"]);
  assert.deepEqual(twoLines("XSP iron fly 10-pt", 18), ["XSP iron fly 10-pt"]);
  for (const name of ["SPX first-hour spread 10-wide", "Nospacesinthisname12"]) assert.equal(twoLines(name, 18).join(" "), name);
});

test("the small charts share one date range, with a mark at each new year", () => {
  const late = strategy("l", "XSP", {}, { equity: { dates: ["2024-03-07", "2026-12-18"], values: [1, 2] } });
  const axis = timeAxis([late, A]);
  assert.deepEqual(axis.domain.map((t) => new Date(t).toISOString().slice(0, 10)), ["2024-01-19", "2026-12-21"]);
  assert.deepEqual(axis.ticks.map((t) => new Date(t).getUTCFullYear()), [2025, 2026]);
  assert.deepEqual(timeAxis([]), { domain: [0, 1], ticks: [] });
  assert.deepEqual(equityRows(A.equity).map((r) => r.value), [1, 2]);
});

test("the dollar axis uses round marks, holds $0 and covers every value", () => {
  assert.deepEqual(moneyAxis([10, 15561]).ticks, [0, 5000, 10000, 15000, 20000]);
  assert.deepEqual(moneyAxis([-5409, 2178]).ticks, [-7500, -5000, -2500, 0, 2500]);
  for (const values of [[1], [-1], [0.3, -0.2], [-7259, 7600], [28131, -1900]]) {
    const { domain, ticks } = moneyAxis(values);
    assert.ok(ticks.includes(0) && ticks.length <= 6, String(ticks));
    assert.ok(domain[0] <= Math.min(0, ...values) && domain[1] >= Math.max(0, ...values));
  }
  assert.deepEqual(moneyAxis([]).ticks, [0]);
  assert.deepEqual(moneyAxis([0, 0]).ticks, [0]);
});

test("shading compares a value with its own peers and leaves zero alone", () => {
  assert.equal(shade(100, [100, -50, undefined]), 45);
  assert.ok(shade(-50, [100, -50]) < 45 && shade(-50, [100, -50]) > 8);
  assert.equal(shade(0, [0, 0]), 0);
  assert.equal(shade(undefined, [1]), 0);
});
