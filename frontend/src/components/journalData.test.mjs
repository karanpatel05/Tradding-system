import assert from "node:assert/strict";
import test from "node:test";

import { tellApart, breakdown, dayFigure, hasSplit, monthTotal, shortName, signedUsd, signedUsdWhole, strategiesIn } from "./journalData.js";

const d1 = { date: "2026-12-22", realized_pnl: 80, by_strategy: [
  { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", pnl: 120, status: "settled" },
  { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", pnl: -40, status: "settled" },
] };
const d2 = { date: "2026-12-23", realized_pnl: 500, pnl_status: "provisional", by_strategy: [
  { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", pnl: 500, status: "provisional", provisional_pnl: 500 },
] };
const old = { date: "2026-12-21", realized_pnl: 10 };

test("money in the app's format", () => {
  assert.equal(signedUsd(120), "+$120.00");
  assert.equal(signedUsd(-40), "−$40.00");
  assert.equal(signedUsd(0), "$0.00");
  assert.equal(signedUsd(null), "—");
  assert.equal(signedUsdWhole(1253.77), "+$1,254");
  assert.equal(signedUsdWhole(-40.4), "−$40");
});

test("short names: known strategies, else the first word", () => {
  assert.equal(shortName("qqq_credit_spread"), "QQQ");
  assert.equal(shortName("xsp_iron_fly", "anything"), "XSP");
  assert.equal(shortName("unattributed"), "Other");
  assert.equal(shortName("new_one", "Gold Momentum"), "Gold");
  assert.equal(shortName("new_one", ""), "new_one");
});

test("a day's figure: total for All, that strategy's own figure, null when absent", () => {
  assert.deepEqual(dayFigure(d1), { pnl: 80, provisional: false });
  assert.deepEqual(dayFigure(d1, "xsp_iron_fly"), { pnl: -40, provisional: false });
  assert.deepEqual(dayFigure(d2, "qqq_credit_spread"), { pnl: 500, provisional: true });
  assert.equal(dayFigure(d2, "xsp_iron_fly"), null);
  assert.equal(dayFigure(old, "qqq_credit_spread"), null); // older server: no split
  assert.equal(dayFigure(null), null);
});

test("month total per filter, provisional carried", () => {
  assert.deepEqual(monthTotal([old, d1, d2]), { pnl: 590, provisional: true, days: 3 });
  assert.deepEqual(monthTotal([old, d1, d2], "qqq_credit_spread"), { pnl: 620, provisional: true, days: 2 });
  assert.deepEqual(monthTotal([old, d1, d2], "xsp_iron_fly"), { pnl: -40, provisional: false, days: 1 });
  assert.deepEqual(monthTotal([], "xsp_iron_fly"), { pnl: 0, provisional: false, days: 0 });
});

test("filter options and the cell line come from the split; none without it", () => {
  assert.deepEqual(strategiesIn([old, d1, d2]), [
    { key: "qqq_credit_spread", label: "QQQ" }, { key: "xsp_iron_fly", label: "XSP" }]);
  assert.equal(hasSplit([old]), false);
  assert.equal(hasSplit([old, d1]), true);
  assert.deepEqual(breakdown(old), []);
  assert.deepEqual(breakdown(d2).map((b) => [b.label, b.pnl, b.provisional]), [["QQQ", 500, true]]);
});

test("by-strategy rows carry fees when the server sends them, and nothing otherwise", async () => {
  const { breakdown } = await import("./journalData.js");
  const day = { by_strategy: [
    { key: "qqq_credit_spread", name: "QQQ", pnl: -25.16, status: "settled", fees: 0.16, fees_status: "estimated" },
    { key: "xsp_iron_fly", name: "XSP", pnl: 10, status: "settled" },
  ] };
  const rows = breakdown(day);
  assert.equal(rows[0].fees, 0.16);
  assert.equal(rows[0].fees_status, "estimated");
  assert.equal("fees" in rows[1], false);
});

// One spread closed before its fill price was read.
const lost = { date: "2026-12-28", realized_pnl: null, unpriced_count: 1, by_strategy: [
  { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", pnl: null, status: "settled", unpriced_count: 1 },
] };
const mixed = { date: "2026-12-29", realized_pnl: 30, unpriced_count: 1, by_strategy: [
  { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", pnl: null, status: "settled", unpriced_count: 1 },
  { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", pnl: 30, status: "settled", unpriced_count: 0 },
] };

test("price unknown: never $0 for a day, a strategy or a month", () => {
  assert.deepEqual(dayFigure(lost), { pnl: null, provisional: false, unpriced: 1 });
  assert.deepEqual(dayFigure(mixed), { pnl: 30, provisional: false, unpriced: 1 });
  assert.deepEqual(dayFigure(mixed, "xsp_iron_fly"), { pnl: 30, provisional: false });
  assert.deepEqual(breakdown(mixed).map((b) => [b.label, b.pnl, b.unpriced]), [["QQQ", null, 1], ["XSP", 30, undefined]]);
  assert.deepEqual(monthTotal([lost]), { pnl: null, provisional: false, days: 1, unpriced: 1 });
  assert.deepEqual(monthTotal([lost, mixed, d1]), { pnl: 110, provisional: false, days: 3, unpriced: 2 });
  assert.deepEqual(monthTotal([lost, mixed], "qqq_credit_spread"), { pnl: null, provisional: false, days: 2, unpriced: 2 });
  assert.deepEqual(monthTotal([lost, mixed], "xsp_iron_fly"), { pnl: 30, provisional: false, days: 1 });
});

test("the trades table says whose a trade is when it could be mixed up", () => {
  const t = (...keys) => keys.map((strategy_key) => ({ strategy_key }));
  assert.equal(tellApart(t("qqq_credit_spread", "qqq_credit_spread")), false);
  assert.equal(tellApart(t("qqq_credit_spread", "qqq_range_edge")), true);
  assert.equal(tellApart(t("qqq_range_edge", "qqq_range_edge")), true);
  assert.equal(tellApart([]), false);
  assert.equal(tellApart(undefined), false);
});
