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
  for (const d of [null, {}, { ibkr_fees: null }, { ibkr_fees: {} }, { ibkr_fees: { strategies: [entry("qqq_credit_spread", { cases: [] })] } }]) {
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
  assert.match(xsp, /one fee per leg, measured on the app's own paper trades\. The scorecard uses a lower estimate\./);
  assert.doesNotMatch(xsp, /early/);
});

test("malformed entries and cases are skipped, never thrown", () => {
  const strategies = [null, 7, "x", {}, entry("iron_fly"), entry("xsp_iron_fly", { name: null, year: {}, cases: [null, 3, {}, fee("alpaca", 1)] })];
  const cards = feeCards({ ibkr_fees: { strategies } }, "All");
  assert.deepEqual(cards.map((c) => [c.key, c.name, c.rows[2].label]), [["xsp_iron_fly", "XSP iron fly", "Latest year P&L"]]);
  assert.deepEqual(cards[0].rows[1].values, [10, undefined, undefined]);
  for (const cases of [null, {}, [null]]) assert.deepEqual(feeCards({ ibkr_fees: { strategies: [entry("xsp_iron_fly", { cases })] } }, "All"), []);
});

test("a fee below zero or a drawdown above zero is unknown", () => {
  const cases = [{ key: "alpaca", fee_per_day: -2, total: 5, this_year: 5, max_drawdown: 5 }, { key: "ibkr_low", fee_per_day: 0, total: 0, this_year: 0, max_drawdown: 0 }];
  const [card] = feeCards({ ibkr_fees: { strategies: [entry("xsp_iron_fly", { cases })] } }, "All");
  assert.deepEqual(card.rows.map((r) => r.show(r.values[0])), ["—", "$5", "$5", "—"]);
  assert.deepEqual(card.rows.map((r) => r.show(r.values[1])), ["$0.00", "$0", "$0", "$0"]);
});

test("the date of IBKR's rates is shown when sent", () => {
  const note = (rates_as_of) => feeCards({ ibkr_fees: { ...data.ibkr_fees, rates_as_of } }, "QQQ")[0].notes[0];
  assert.match(note("2026-12-26"), /IBKR rates as of Dec 26, 2026\.$/);
  assert.doesNotMatch(note(undefined), /as of/);
});
