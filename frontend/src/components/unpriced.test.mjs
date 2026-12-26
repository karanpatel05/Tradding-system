import assert from "node:assert/strict";
import test from "node:test";

import { accountPeriods } from "./strategyData.js";
import { missingFigures } from "./positionsData.js";
import { sumUnpriced, unpricedCount, unpricedNote } from "./unpriced.js";

test("the count: only a positive whole number; an older server's missing key is none", () => {
  assert.equal(unpricedCount({ unpriced_count: 2 }), 2);
  assert.equal(unpricedCount({ month_unpriced_count: 1 }, "month_unpriced_count"), 1);
  for (const row of [undefined, null, {}, { unpriced_count: 0 }, { unpriced_count: null }, { unpriced_count: "1" }, { unpriced_count: -1 }]) assert.equal(unpricedCount(row), 0);
  assert.equal(sumUnpriced([{ unpriced_count: 1 }, undefined, { unpriced_count: 2 }]), 3);
});

test("the note: what a figure leaves out, or that nothing in it has a price", () => {
  assert.equal(unpricedNote(1), "excludes 1 trade, price unknown");
  assert.equal(unpricedNote(2), "excludes 2 trades, price unknown");
  assert.equal(unpricedNote(1, false), "1 trade, price unknown");
  assert.equal(unpricedNote(0), null);
  assert.equal(unpricedNote(undefined), null);
});

test("Overview's month and year: each its own count, and no double warning", () => {
  const known = { ready: true, month_pnl: 5, year_pnl: 5, month_unpriced_count: 0, year_unpriced_count: 1 };
  const none = { ready: true, month_pnl: null, year_pnl: 40, month_unpriced_count: 1, year_unpriced_count: 1 };
  assert.deepEqual(accountPeriods([known, none]), { month: 5, year: 45, missing: 0, monthUnpriced: 1, yearUnpriced: 2 });
  assert.equal(accountPeriods([{ ready: true, month_pnl: null, year_pnl: null }]).missing, 1, "still missing without a count");
  assert.deepEqual(accountPeriods([{ ready: false, month_unpriced_count: 4 }]), { month: null, year: null, missing: 0 });
});

test("Positions: an unknown price is not also reported as missing data", () => {
  assert.equal(missingFigures({ a: { realized_pnl: null, unrealized_pnl: 0, unpriced_count: 1 } }, ["a"]), 0);
  assert.equal(missingFigures({ a: { realized_pnl: null, unrealized_pnl: 0 } }, ["a"]), 1);
  assert.equal(missingFigures({ a: { realized_pnl: null, unrealized_pnl: null, unpriced_count: 1 } }, ["a"]), 1);
});
