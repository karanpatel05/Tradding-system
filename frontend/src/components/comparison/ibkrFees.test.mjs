import assert from "node:assert/strict";
import test from "node:test";
import { feeCards } from "./ibkrFees.js";

// Invented figures.
const fee = (key, n) => ({ key, fee_per_day: n, total: 10 * n, this_year: n, max_drawdown: -n });
const entry = (key, extra = {}) => ({
  key, name: key, days: 3, from: "2024-02-01", to: "2026-12-24", year: 2026,
  cases: [fee("ibkr_high", 3), fee("alpaca", 1), fee("ibkr_low", 2)], ...extra,
});
const data = { ibkr_fees: { strategies: [entry("qqq_credit_spread"), entry("xsp_iron_fly")] } };
const keys = (underlying) => feeCards(data, underlying).map((c) => c.key);

test("the underlying filter picks the cards", () => {
  assert.deepEqual(keys("All"), ["qqq_credit_spread", "xsp_iron_fly"]);
  assert.deepEqual(keys("QQQ"), ["qqq_credit_spread"]);
  assert.deepEqual(keys("XSP"), ["xsp_iron_fly"]);
  assert.deepEqual(keys("SPY"), []);
});

test("no cards without figures", () => {
  for (const d of [null, {}, { ibkr_fees: null }, { ibkr_fees: {} }, { ibkr_fees: { strategies: [entry("qqq", { cases: [] })] } }]) {
    assert.deepEqual(feeCards(d, "All"), []);
  }
});

test("columns are matched by name, not by the order sent; a missing case is unknown", () => {
  const total = (d) => feeCards(d, "All")[0].rows[1].values;
  assert.deepEqual(total(data), [10, 20, 30]);
  assert.deepEqual(total({ ibkr_fees: { strategies: [entry("xsp_iron_fly", { cases: [fee("alpaca", 1)] })] } }), [10, undefined, undefined]);
});

test("the year row carries the year", () => {
  assert.equal(feeCards(data, "QQQ")[0].rows[2].label, "2026 P&L");
});

test("each card says why it differs from the scorecard; only QQQ warns about early closing", () => {
  const [qqq, xsp] = feeCards(data, "All").map((c) => c.notes.join(" "));
  assert.match(qqq, /separate backtest from the scorecard's first-hour spread \$1, which has no fees, starts earlier and prices some entries differently\..*closes the spread early/);
  assert.match(xsp, /\$0\.61 a leg\. The scorecard uses \$0\.55\./);
  assert.doesNotMatch(xsp, /early/);
});
