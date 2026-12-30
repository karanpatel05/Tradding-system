// Made-up figures.
import assert from "node:assert/strict";
import test from "node:test";
import { appKeyOf, backtestFor } from "../comparison/appStrategies.js";
import { totalSigned } from "../comparison/comparisonData.js";
import { realRecord } from "../strategyData.js";
import { backtestTree, fits, savedForm, savedReport } from "./backtestDays.js";
import { pauseRow } from "./pauseRow.js";

const S = { strategy: "qqq_1w", equity: { dates: ["2026-12-30", "2027-01-04", "2027-01-06"], values: [10, 5, 25] }, years: { 2026: 10, 2027: 15 },
  months: { "2026-12": 10, "2027-01": 15 }, missing_days: ["2027-01-05"], checked_through: "2027-01-06" };
const OTHER = { strategy: "x", equity: { dates: ["2026-12-29", "2027-01-07", "2027-01-08"], values: [1, 2, 3] }, missing_days: [], checked_through: "2027-01-08" };

test("year, month, day: published totals, and every day without a result says why", () => {
  const [y27, y26] = backtestTree(S, [S, OTHER]);
  assert.deepEqual([y27.year, y27.total, y27.up, y27.down], ["2027", 15, 1, 1]);
  assert.deepEqual(y27.months[0].days, [{ date: "2027-01-08", why: "no result yet" }, { date: "2027-01-07", why: "no result yet" }, { date: "2027-01-06", pnl: 20 },
    { date: "2027-01-05", why: "no data" }, { date: "2027-01-04", pnl: -5 }]);
  assert.deepEqual(y26.months.map((m) => [m.month, m.total, m.days.length]), [["2026-12", 10, 1]], "nothing from before its first day");
});

test("a day's options are shown only when they make up exactly that day's result", () => {
  const spread = { status: "traded", gross_pnl: 20, net_pnl: 19.89 };
  assert.equal(fits("spread", spread, 20), true);
  assert.equal(fits("spread", spread, 19.89), false, "QQQ's published result is before fees");
  assert.equal(fits("spread", spread, -18), false);
  const fly = { legs: [{}], gross_pnl: 23.3, net_pnl: 20, contracts: 1 };
  assert.equal(fits("fly", fly, 20), true, "XSP's is after fees");
  assert.equal(fits("fly", { ...fly, legs: null }, 20), false);
  for (const t of [undefined, { status: "skipped", gross_pnl: 20 }]) assert.equal(fits("spread", t, 20), false);
  assert.deepEqual([savedForm("qqq_1w").form, savedForm("xsp_ironfly").form, savedForm("spx_5w")], ["spread", "fly", null]);
  assert.equal(savedReport("qqq_1w", [{ id: "a", kind: "other" }, { id: "b", kind: "daily-backtest" }]).id, "b");
});

test("pairs, totals and records", () => {
  assert.equal(backtestFor([S], "qqq_credit_spread"), S);
  assert.equal(backtestFor([S], "unknown_strategy"), null);
  assert.deepEqual([appKeyOf("qqq_re_1w"), appKeyOf("spx_5w")], ["qqq_range_edge", null]);
  assert.deepEqual([totalSigned(1234.4), totalSigned(-5), totalSigned(0.2)], ["+$1,234", "−$5", "$0"]);
  assert.equal(realRecord({ source: "backtest", trades: 40, win_rate: 0.9 }), null, "a backtest is never a strategy's own record");
  assert.equal(realRecord({ source: "sessions", sessions: 4, win_rate: 0.5 }).count, 4);
});

test("Running now: whoever is on, or whose pause isn't done and read yet", () => {
  const s = (key, state, more) => ({ key, ready: true, status: state === "running" ? "scanning" : "stopped", controls: { state, running: state === "running" }, ...more });
  const keys = (...a) => pauseRow(...a).map((x) => x.row.key);
  const list = [s("a", "running"), s("b", "paused"), s("c", "managing_exits"), s("d", "running", { external_runner: true }), s("e", "running", { archived: true })];
  assert.deepEqual(keys(list), ["a", "c"]);
  assert.deepEqual(keys(list, {}, { b: true }), ["a", "b", "c"], "still waiting for its answer");
  assert.deepEqual(keys(list, { b: { text: "Paused." } }), ["a", "b", "c"], "its answer hasn't been closed");
  assert.deepEqual(keys(list, { b: { text: "x", closed: true } }), ["a", "c"]);
  const unsaved = pauseRow([s("b", "paused", { status: "scanning" })], { b: { again: true, closed: true } });
  assert.equal(unsaved[0].on, true, "a pause that wasn't saved still offers Pause");
  assert.deepEqual(keys(null), []);
});
