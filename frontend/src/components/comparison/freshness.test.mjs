import assert from "node:assert/strict";
import test from "node:test";

import { columnsFor, sortStrategies } from "./comparisonData.js";
import { freshnessNotes, hasDates, missingCount, staleText } from "./freshness.js";

const row = (name, extra = {}) => ({ name, stats: {}, checked_through: "2026-12-24", behind: false, missing_days: [], status_note: null, ...extra });
const NOTE = "12-22 is missing: no XSP opening price.";

test("notes: the server's sentence once per group of strategies, nothing when all is well", () => {
  assert.deepEqual(freshnessNotes([row("A"), row("B")]), []);
  assert.deepEqual(freshnessNotes([row("A", { status_note: NOTE }), row("B"), row("C", { status_note: NOTE }), row("D", { status_note: NOTE })]),
    [{ names: "A, C and D", text: NOTE }]);
  assert.deepEqual(freshnessNotes([row("A", { behind: true, checked_through: "2026-12-21" })]),
    [{ names: "A", text: "Behind: data through Dec 21, 2026." }]);
  assert.match(freshnessNotes([row("A", { behind: true, checked_through: null })])[0].text, /an unknown date/);
});

test("old gaps are a quiet count, never a note; unknown is not zero", () => {
  const gaps = row("A", { missing_days: ["2024-05-01", "2024-05-02"] });
  assert.equal(missingCount(gaps), 2);
  assert.deepEqual(freshnessNotes([gaps]), []);
  assert.equal(missingCount(row("A")), 0);
  assert.equal(missingCount(row("A", { missing_days: null })), null);
  assert.equal(missingCount({}), null);
});

test("a file from before these fields: no dates, no notes, no claim to be current", () => {
  const old = { name: "A", stats: {} };
  assert.equal(hasDates([old]), false);
  assert.equal(columnsFor([old]).some((c) => c.key === "checked_through"), false);
  assert.deepEqual(freshnessNotes([old, { ...old, behind: null, status_note: null }]), []);
  for (const stale of [undefined, null, false]) assert.equal(staleText({ stale }), null);
});

test("the date column appears once any strategy has one, and sorts with unknown last", () => {
  const list = [row("A", { checked_through: "2026-12-24" }), row("B", { checked_through: null }), row("C", { checked_through: "2026-12-21" })];
  assert.equal(columnsFor(list).some((c) => c.key === "checked_through"), true);
  assert.deepEqual(sortStrategies(list, "checked_through", "ascending").map((s) => s.name), ["C", "A", "B"]);
  assert.deepEqual(sortStrategies(list, "checked_through", "descending").map((s) => s.name), ["A", "C", "B"]);
});

test("the stale banner names the last day the update covered", () => {
  assert.match(staleText({ stale: true, expected_through: "2026-12-24", data_through: "2026-12-23" }), /covered Dec 24, 2026/);
  assert.match(staleText({ stale: true, data_through: "2026-12-23" }), /covered Dec 23, 2026/);
});
