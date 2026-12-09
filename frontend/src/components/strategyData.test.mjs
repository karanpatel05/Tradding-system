import assert from "node:assert/strict";
import test from "node:test";

import {
  allocatedCapital,
  allocationBudget,
  canToggle,
  fundLine,
  fundSizing,
  fundTotals,
  netCreditParts,
  netCreditText,
  pnlPercent,
  recordFigures,
  sumKnown,
  positionText,
  scheduledMinutes,
  settlementPending,
  strategyStatus,
  todayPnl,
  todayTitle,
  unitsText,
  withReplacements,
} from "./strategyData.js";

const qqq = {
  key: "qqq_credit_spread", ready: true, archived: false, running: true, capital_allocation: 1000,
  sizing: { method: "fund_allocation", editable: false, amount: 500, budget: null, applies_to_allocated_capital: false,
    units: 0, unit_label: "spread", basis: "projected", percent: 50 },
  controls: { state: "running", label: "Running", running: true, can_start: false, can_pause: true, blocked_reason: null },
};
const spy = {
  key: "spy_iron_fly", ready: true, archived: false, running: true, capital_allocation: 5000,
  sizing: { method: "fund_allocation", editable: false, amount: 6102.5, budget: null, applies_to_allocated_capital: false,
    units: 1, unit_label: "fly", basis: "today", percent: 50 },
  controls: { state: "managing_exits", label: "Managing exits", running: true, can_start: false, can_pause: false,
    blocked_reason: "Finishing the existing SPY session" },
};

const budgeted = {
  key: "budgeted", ready: true, archived: false, running: true, capital_allocation: 2500,
  sizing: { method: "allocation", editable: true, amount: 2500, budget: 2500, applies_to_allocated_capital: true },
};

test("allocated capital adds only dollar budgets of running strategies", () => {
  // SPY and QQQ size from the fund allocation: neither is a dollar budget.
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

test("scheduled events become New York minutes, skipping a skipped entry", () => {
  const day = [{ kind: "entry", at: "2026-11-30T09:45:00-05:00" }, { kind: "exit", at: "2026-11-30T16:00:00-05:00" }];
  assert.deepEqual(scheduledMinutes(day), { entry: 585, exit: 960 });
  assert.deepEqual(scheduledMinutes([{ ...day[0], skipped: true }, day[1]]), { entry: null, exit: 960 });
  assert.equal(scheduledMinutes([]), null);
});

test("fund sizing reads only fund-allocation sizing", () => {
  assert.deepEqual(fundSizing({ sizing: spy.sizing }), { amount: 6102.5, units: 1, unit: "fly", basis: "today", percent: 50 });
  assert.equal(fundSizing({ sizing: budgeted.sizing }), null);
  assert.equal(fundSizing({}), null);
});

test("fund lines pluralize the unit and show the basis", () => {
  const usd = (n) => `$${n}`;
  assert.equal(fundLine(spy.sizing, usd), "Fund $6102.5 \u00b7 1 fly (today)");
  assert.equal(fundLine(qqq.sizing, usd), "Fund $500 \u00b7 0 spreads (projected)");
  assert.equal(fundLine({ ...spy.sizing, units: 2 }, usd), "Fund $6102.5 \u00b7 2 flies (today)");
  assert.equal(fundLine({ ...spy.sizing, amount: null, basis: null }, usd), null);
  assert.equal(unitsText(null, "fly"), "\u2014");
});


test("SPY shows as archived once XSP is live, unless SPY itself is still running", () => {
  const xsp = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", ready: true, archived: false };
  const spy = { key: "spy_iron_fly", name: "SPY 0DTE Iron Fly", ready: true, archived: false, running: false,
    controls: { state: "paused", label: "Paused", running: false, can_start: true, can_pause: false } };
  const [s] = withReplacements([spy, xsp]);
  assert.equal(s.archived, true);
  assert.equal(s.replaced_by, "xsp_iron_fly");
  assert.equal(s.controls.can_start, false);
  assert.equal(s.controls.blocked_reason, "Replaced by XSP 0DTE Iron Fly");
  // Still running (e.g. managing an open fly): keep the live row so it can be paused.
  const running = { ...spy, running: true, controls: { ...spy.controls, running: true, can_pause: true } };
  assert.equal(withReplacements([running, xsp])[0].archived, false);
  // XSP not ready or archived, or missing: SPY stays as it is.
  assert.equal(withReplacements([spy, { ...xsp, ready: false }])[0].archived, false);
  assert.equal(withReplacements([spy])[0].archived, false);
  // Already archived by the server: unchanged.
  const archived = { ...spy, archived: true };
  assert.equal(withReplacements([archived, xsp])[0], archived);
});

test("fund totals add today's funds and list each share", () => {
  const fund = (key, uni, amount, percent, basis = "today") => ({ key, name: key, universe: [uni], ready: true, archived: false,
    sizing: { method: "fund_allocation", amount, percent, basis, units: 1, unit_label: "spread" } });
  const totals = fundTotals([fund("qqq", "QQQ", 40425.1, 40), fund("spy", "SPY", 60637.64, 60)]);
  assert.deepEqual(totals, { amount: 101062.74, basis: "today",
    parts: [{ key: "qqq", label: "QQQ", percent: 40 }, { key: "spy", label: "SPY", percent: 60 }] });
  assert.equal(fundTotals([fund("qqq", "QQQ", null, null, null), fund("spy", "SPY", 1, 60)]).amount, null);
  assert.equal(fundTotals([{ key: "x", ready: true, sizing: { method: "allocation" } }]), null);
});

test("today is realized plus open P&L from the live row", () => {
  // XSP: a stopped call booked -1040; the open put side is up 320 at mid.
  const xsp = todayPnl({ realized_pnl: -1040, unrealized_pnl: 320, positions: [{}] });
  assert.deepEqual(xsp, { value: -720, realized: -1040, open: 320, live: true, approximate: false, reason: null, pending: false });
  // QQQ: 50 spreads open, nothing closed yet: today is all open P&L.
  assert.equal(todayPnl({ realized_pnl: 0, unrealized_pnl: -275.5 }).value, -275.5);
  // A leg with no usable quote: open P&L unknown, so today is unknown, realized still shown.
  const noQuote = todayPnl({ realized_pnl: -12, unrealized_pnl: null });
  assert.equal(noQuote.value, null);
  assert.equal(noQuote.realized, -12);
  // The server's approximate flag (an unquoted long wing) and its reason carry through.
  const approx = todayPnl({ realized_pnl: 0, unrealized_pnl: 60, approximate: true, approximate_reason: "No current quote for long leg(s) X" });
  assert.equal(approx.approximate, true);
  assert.equal(approx.reason, "No current quote for long leg(s) X");
  assert.equal(todayPnl({ realized_pnl: 0, unrealized_pnl: null, approximate: true }).approximate, false);
  // Contracts awaiting their expiration outcome.
  assert.equal(todayPnl({ realized_pnl: -59, unrealized_pnl: 0, expiry_unconfirmed: true }).pending, true);
  // No live row: realized only, marked as not live.
  assert.deepEqual(todayPnl(undefined, 75), { value: 75, realized: 75, open: null, live: false, approximate: false, reason: null, pending: false });
});

test("today tooltip separates a failing live poll from one not answered yet", () => {
  const fallback = todayPnl(undefined, 75);
  assert.equal(todayTitle(fallback), "Realized P&L today; live open P&L not loaded yet");
  assert.equal(todayTitle(fallback, { liveFailed: true }), "Realized P&L today. Live P&L unavailable");
  assert.equal(todayTitle(fallback, { externalRunner: true, liveFailed: true }), "Tracked by the external runner, not this app");
  const live = todayPnl({ realized_pnl: 10, unrealized_pnl: 5 });
  assert.equal(todayTitle(live, { liveFailed: true }), "Realized today plus open P&L marked to the current mid");
  const pending = todayPnl({ realized_pnl: -59, unrealized_pnl: 0, expiry_unconfirmed: true });
  assert.match(todayTitle(pending), /Excludes contracts awaiting their expiration outcome$/);
});

test("net credit shows the booked fill per unit times quantity", () => {
  // XSP iron fly: combo fill average, not the limit.
  assert.equal(netCreditText({ per_unit: 3.32, quantity: 10, multiplier: 100, total: 3320 }), "Net credit 3.32 × 10 = $3,320");
  assert.equal(netCreditText({ per_unit: 4.05, quantity: 10, multiplier: 100, total: 4050 }), "Net credit 4.05 × 10 = $4,050");
  // QQQ credit spread: actual fill after reprices; total from the server wins.
  assert.equal(netCreditText({ per_unit: 0.33, quantity: 54, multiplier: 100, total: 1782 }), "Net credit 0.33 × 54 = $1,782");
  assert.equal(netCreditText({ per_unit: 0.335, quantity: 3, multiplier: 100, total: 100.5 }), "Net credit 0.335 × 3 = $100.50");
  // Without a total, only an explicit multiplier is used.
  assert.equal(netCreditText({ per_unit: 0.41, quantity: 52, multiplier: 100 }), "Net credit 0.41 × 52 = $2,132");
  assert.equal(netCreditText({ per_unit: 0.41, quantity: 52 }), null);
  // Nothing to show without an entry.
  assert.equal(netCreditText(null), null);
  assert.equal(netCreditText(undefined), null);
  assert.equal(netCreditText({ per_unit: null, quantity: 10, total: 0 }), null);
  assert.equal(netCreditText({ per_unit: 0.4, quantity: 0, multiplier: 100, total: 0 }), null);
});

test("P&L percent is measured against the strategy's fund", () => {
  assert.equal(pnlPercent(1674, 54330.1).toFixed(2), "3.08");
  assert.equal(pnlPercent(-980, 54330.1).toFixed(2), "-1.80");
  assert.equal(pnlPercent(0, 54330.1), 0);
  assert.equal(pnlPercent(100, 0), null);
  assert.equal(pnlPercent(null, 54330.1), null);
  assert.equal(pnlPercent(100, null), null);
});

test("sums only known values", () => {
  assert.equal(sumKnown([1674, 450]), 2124);
  assert.equal(sumKnown([1674, null, undefined]), 1674);
  assert.equal(sumKnown([null, NaN]), null);
  assert.equal(sumKnown([]), null);
});

test("net credit parts give the highlighted amount and its math", () => {
  assert.deepEqual(netCreditParts({ per_unit: 0.33, quantity: 54, multiplier: 100, total: 1782 }),
    { value: 1782, amount: "$1,782", price: "0.33", qty: "54", multiplier: 100 });
  assert.equal(netCreditParts({ per_unit: 3.32, quantity: 10, total: 3320 }).multiplier, null);
  assert.equal(netCreditParts(null), null);
});

test("track record figures normalise sessions, paper and backtest records", () => {
  const sessions = recordFigures({ source: "sessions", sessions: 10, wins: 5, win_rate: 0.5, net_pnl: 6327, max_drawdown: -199, first_date: "2026-11-24" });
  assert.deepEqual(sessions, { source: "sessions", count: 10, unit: "sessions", wins: 5, winRate: 0.5, drawdownUsd: -199, drawdownPct: null, net: 6327, since: "2026-11-24" });
  const paper = recordFigures({ source: "paper", sessions: 4, win_rate: 0.75, net_pnl: 120, max_drawdown: 0 });
  assert.equal(paper.wins, 3);
  assert.equal(paper.drawdownUsd, 0);
  const backtest = recordFigures({ source: "backtest", trades: 40, win_rate: 0.6, max_drawdown_pct: -0.084 });
  assert.equal(backtest.unit, "trades");
  assert.equal(backtest.wins, 24);
  assert.equal(backtest.drawdownPct, -0.084);
  assert.equal(backtest.drawdownUsd, null);
  assert.equal(recordFigures({ source: "external", note: "runs elsewhere" }), null);
  assert.equal(recordFigures({ source: "sessions", sessions: 0 }), null);
  assert.equal(recordFigures(null), null);
});
