import assert from "node:assert/strict";
import test from "node:test";

import {
  allocatedCapital,
  allocationBudget,
  fixedSizing,
  canToggle,
  positionText,
  scheduledMinutes,
  settlementPending,
  sizingEquity,
  strategyStatus,
} from "./strategyData.js";

const qqq = {
  key: "qqq_credit_spread", ready: true, archived: false, running: true, capital_allocation: 1000,
  sizing: { method: "fixed_size", editable: false, amount: null, budget: null, applies_to_allocated_capital: false,
    units: 1, unit_label: "spread", rule: { max_units: 1 } },
  controls: { state: "running", label: "Running", running: true, can_start: false, can_pause: true, blocked_reason: null },
};
const spy = {
  key: "spy_iron_fly", ready: true, archived: false, running: true, capital_allocation: 5000,
  sizing: { method: "strategy_equity", editable: false, amount: 6102.5, budget: null, applies_to_allocated_capital: false,
    starting_equity: 5000, units: 1, rule: { capital_per_unit: 5000 } },
  controls: { state: "managing_exits", label: "Managing exits", running: true, can_start: false, can_pause: false,
    blocked_reason: "Finishing the existing SPY session" },
};

const budgeted = {
  key: "budgeted", ready: true, archived: false, running: true, capital_allocation: 2500,
  sizing: { method: "allocation", editable: true, amount: 2500, budget: 2500, applies_to_allocated_capital: true },
};

test("allocated capital adds only dollar budgets of running strategies", () => {
  // QQQ is a fixed size and SPY sizes from its own equity: neither is a dollar budget.
  assert.equal(allocatedCapital([qqq, spy]), 0);
  assert.equal(allocatedCapital([qqq, spy, budgeted]), 2500);
  assert.equal(allocationBudget(spy), null);
  assert.equal(allocationBudget(qqq), null);
  assert.equal(allocationBudget(budgeted), 2500);
  // A response without the sizing block keeps the old sum.
  assert.equal(allocatedCapital([{ ready: true, archived: false, running: true, capital_allocation: 700 }]), 700);
});

test("controls decide status and the toggle without strategy names", () => {
  assert.deepEqual(strategyStatus(spy), { label: "Managing exits", cls: "live", title: undefined });
  assert.equal(canToggle(spy), false);
  assert.equal(canToggle(qqq), true);
  const blocked = { ...qqq, controls: { state: "blocked", label: "Blocked", can_start: false, can_pause: false, blocked_reason: "Routing off" } };
  assert.deepEqual(strategyStatus(blocked), { label: "Blocked", cls: "blocked", title: "Routing off" });
  assert.equal(strategyStatus({ ready: true, status: "exiting" }).label, "Managing exits");   // legacy fields
});

test("the position fact reads every leg from holdings", () => {
  const legs = ["C", "P", "C", "P"].map((r, i) => ({ symbol: `SPY261130${r}0066${i}000`, side: i < 2 ? "short" : "long", quantity: 1, entry_price: 1 }));
  const legacy = { symbol: "SPY261130P00650000", side: "buy", quantity: 1, entry_price: 0.25 };
  assert.equal(positionText({ holdings: { positions: legs }, position: legacy }, "Flat"), "4 open legs");
  assert.equal(positionText({ holdings: { positions: [legs[0]] } }, "Flat"), "Short 1 SPY261130C00660000 @ 1");
  assert.equal(positionText({ holdings: { positions: [] }, position: legacy }, "Awaiting settlement"), "Awaiting settlement");
  assert.equal(positionText({ position: legacy }, "Flat"), "Buy 1 SPY261130P00650000 @ 0.25");
});

test("pending settlement prefers the live ledger, then the detail snapshot", () => {
  assert.equal(settlementPending(undefined, { holdings: { pending_settlement: true } }, null), true);
  assert.equal(settlementPending(false, { holdings: { pending_settlement: true } }, null), false);
  assert.equal(settlementPending(undefined, {}, { status: "expiry_pending" }), true);
});

test("sizing equity comes only from read-only equity sizing", () => {
  assert.deepEqual(sizingEquity({ sizing: spy.sizing }), { equity: 6102.5, starting: 5000, perFly: 5000, units: 1 });
  assert.equal(sizingEquity({ sizing: qqq.sizing }, { equity: 1 }), null);
  assert.deepEqual(sizingEquity({}, { equity: 1 }), { equity: 1 });
});

test("scheduled events become New York minutes, skipping a skipped entry", () => {
  const day = [{ kind: "entry", at: "2026-11-30T09:45:00-05:00" }, { kind: "exit", at: "2026-11-30T16:00:00-05:00" }];
  assert.deepEqual(scheduledMinutes(day), { entry: 585, exit: 960 });
  assert.deepEqual(scheduledMinutes([{ ...day[0], skipped: true }, day[1]]), { entry: null, exit: 960 });
  assert.equal(scheduledMinutes([]), null);
});

test("fixed size comes only from fixed-size sizing", () => {
  assert.deepEqual(fixedSizing({ sizing: qqq.sizing }), { max_contracts: 1 });
  assert.equal(fixedSizing({ sizing: spy.sizing }, { max_contracts: 1 }), null);
  assert.deepEqual(fixedSizing({}, { max_contracts: 1 }), { max_contracts: 1 });
  assert.equal(sizingEquity({ sizing: qqq.sizing }), null);
});
