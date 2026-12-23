import assert from "node:assert/strict";
import test from "node:test";

import { fundFor, minRuleApplies, positionFor, sizedPosition } from "./allocationSizing.js";

test("position: 0 for no fund, 1 below one unit, else whole units (#190's rule)", () => {
  assert.equal(positionFor(0, 3000), 0);
  assert.equal(positionFor(-5, 3000), 0);
  assert.equal(positionFor(0.004, 3000), 0); // rounds to $0.00
  assert.equal(positionFor(0.01, 3000), 1);
  assert.equal(positionFor(2999.99, 3000), 1);
  assert.equal(positionFor(3000, 3000), 1);
  assert.equal(positionFor(5999.99, 3000), 1);
  assert.equal(positionFor(6000, 3000), 2);
  assert.equal(positionFor(64009.63, 3000), 21);
  assert.equal(positionFor(999.5, 1000), 1);
  assert.equal(positionFor(12345, 1000), 12);
  assert.equal(positionFor(500, 0), 0);
});

test("the minimum rule is flagged only below one unit and above zero", () => {
  assert.equal(minRuleApplies(2999.99, 3000), true);
  assert.equal(minRuleApplies(3000, 3000), false);
  assert.equal(minRuleApplies(0, 3000), false);
});

test("the live cap is a maximum, never a minimum; 0 stops entries", () => {
  assert.deepEqual(sizedPosition(64009.63, 3000, 1), { units: 1, minRule: false, capped: true });
  assert.deepEqual(sizedPosition(64009.63, 3000, 50), { units: 21, minRule: false, capped: false });
  assert.deepEqual(sizedPosition(800, 1000, 1), { units: 1, minRule: true, capped: false });
  assert.deepEqual(sizedPosition(800, 1000, 0), { units: 0, minRule: false, capped: true });
  assert.deepEqual(sizedPosition(800, 1000, null), { units: 1, minRule: true, capped: false });
  assert.deepEqual(sizedPosition(0, 1000, 5), { units: 0, minRule: false, capped: false });
});

test("fund from equity and percent, to the cent", () => {
  assert.equal(fundFor(128019.26, 50), 64009.63);
  assert.equal(fundFor(1000, 33.33), 333.3);
});
