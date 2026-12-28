import assert from "node:assert/strict";
import test from "node:test";

import {
  allocatedCapital,
  allocationBudget,
  canToggle,
  fundLine,
  fundSizing,
  fundTotals,
  heldToExpiry,
  isProvisional,
  netCreditParts,
  netCreditText,
  pnlPercent,
  provisionalPart,
  recordFigures,
  riskFigures,
  sumKnown,
  positionText,
  scheduledMinutes,
  sessionDayLabel,
  strategyNotices,
  settlementPending,
  strategyStatus,
  todayPnl,
  todayTitle,
  unitsText,
  listedStrategies,
  REMOVED_STRATEGIES,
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
  assert.deepEqual(fundSizing({ sizing: spy.sizing }), { amount: 6102.5, units: 1, unit: "fly", basis: "today", percent: 50, cap: null });
  // Live mode's per-strategy cap (sizing.rule.max_units); units is already min(sizing, cap).
  assert.equal(fundSizing({ sizing: { ...spy.sizing, units: 1, rule: { capital_per_unit: 5000, max_units: 1 } } }).cap, 1);
  assert.equal(fundSizing({ sizing: { ...spy.sizing, rule: { capital_per_unit: 5000, max_units: null } } }).cap, null);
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


test("removed strategies (SPY, ADR-0013) drop out of the list unless still running", () => {
  assert.equal(REMOVED_STRATEGIES.has("spy_iron_fly"), true);
  const xsp = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", ready: true, archived: false };
  const qqq2 = { key: "qqq_credit_spread", ready: true, archived: false };
  const spy = { key: "spy_iron_fly", name: "SPY 0DTE Iron Fly", ready: true, archived: true, running: false,
    controls: { state: "archived", running: false } };
  assert.deepEqual(listedStrategies([qqq2, spy, xsp]).map((s) => s.key), ["qqq_credit_spread", "xsp_iron_fly"]);
  // Server not yet updated and SPY not archived there: still hidden.
  assert.deepEqual(listedStrategies([{ ...spy, archived: false }]).map((s) => s.key), []);
  // Still running (e.g. managing a leftover position): kept so it can be paused.
  const running = { ...spy, controls: { ...spy.controls, running: true } };
  assert.deepEqual(listedStrategies([running, xsp]).map((s) => s.key), ["spy_iron_fly", "xsp_iron_fly"]);
  assert.deepEqual(listedStrategies(null), []);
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
  assert.deepEqual(xsp, { value: -720, realized: -1040, open: 320, live: true, approximate: false, reason: null, pending: false, provisional: false });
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
  assert.deepEqual(todayPnl(undefined, 75), { value: 75, realized: 75, open: null, live: false, approximate: false, reason: null, pending: false, provisional: false });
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

test("risk card reads only the strategy's own risk shape, never the old zeroed one", () => {
  // The old generic engine response for XSP: equity 0, limit 0, halted. Never shown.
  assert.equal(riskFigures({ equity: 0, max_risk: 0, daily_loss_limit: -0, halted: true, realized_today: -1399.42 }), null);
  assert.equal(riskFigures(null), null);
  const xsp = riskFigures({ source: "strategy", equity: 55399.52, equity_source: "fund allocation", equity_basis: "today",
    halted: false, halt_reason: null, realized_today: -1399.42, daily_loss_limit: -2770, daily_loss_rule: "$1,000 per fly",
    max_risk: 6680, max_risk_rule: "wing width minus credit", open_positions: 3, daily_loss_breached: false, session_status: "open" });
  assert.equal(xsp.halted, false);
  assert.equal(xsp.dailyLossLimit, -2770);
  assert.equal(Math.round(xsp.limitUsedPct), 51);
  assert.equal(xsp.realizedToday, -1399.42);
  assert.equal(xsp.equity, 55399.52);
  assert.equal(xsp.equityBasis, "Today's 09:30 snapshot");
  assert.equal(xsp.maxRisk, 6680);
  assert.equal(xsp.openPositions, 3);
  assert.equal(xsp.breached, false);
  assert.equal(xsp.sessionStatus, "open");
  assert.equal(riskFigures({ source: "strategy", equity_basis: "projected" }).equityBasis, "Projected at live equity");
  // QQQ: no daily stop and no halt flag; max loss unknown before entry.
  const qqq = riskFigures({ source: "strategy", halted: false, daily_loss_limit: null, daily_loss_rule: "No daily stop",
    max_risk: null, realized_today: 0, open_positions: 0 });
  assert.equal(qqq.dailyLossLimit, null);
  assert.equal(qqq.dailyLossRule, "No daily stop");
  assert.equal(qqq.maxRisk, null);
  assert.equal(riskFigures({ source: "risk_engine", equity: 1000, halted: false }), null);
  assert.equal(riskFigures({ source: "strategy", daily_loss_breached: true }).breached, true);
  // A halt is shown only when the strategy's real flag is set, with its reason.
  const halted = riskFigures({ source: "strategy", halted: true, halt_reason: "Daily loss limit reached", realized_today: -3000, daily_loss_limit: -2770 });
  assert.equal(halted.halted, true);
  assert.equal(halted.haltReason, "Daily loss limit reached");
  assert.equal(halted.dailyLossLimit, -2770);
  // No limit: null, never a zero shown as if it were real.
  const none = riskFigures({ source: "strategy", halted: false, daily_loss_limit: null, daily_loss_rule: "No daily-loss limit", realized_today: 450, equity: null });
  assert.equal(none.dailyLossLimit, null);
  assert.equal(none.limitUsedPct, null);
  assert.equal(none.equity, null);
  assert.equal(riskFigures({ source: "strategy", daily_loss_limit: 0 }).dailyLossLimit, null);
  // A gain uses none of the limit.
  assert.equal(riskFigures({ source: "strategy", daily_loss_limit: -30, realized_today: 12 }).limitUsedPct, null);
});

test("a QQQ spread held to expiry reads as held, not as an error or generic expiry wait", () => {
  const held = heldToExpiry({ status: "expiry_pending", reason: "held to expiry at max loss: the spread is worth its full $1.00 width, so the capped close can't fill; awaiting broker exercise/assignment",
    held_expected_pnl: -4226, held_settles: "awaiting broker exercise/assignment", held_settles_on: "2026-12-15" });
  assert.equal(held.expectedPnl, -4226);
  assert.equal(held.settlesOn, "2026-12-15");
  assert.equal(held.settles, "awaiting broker exercise/assignment");
  assert.equal(held.settled, false);
  assert.match(held.reason, /capped close can't fill/);
  // The summary block carries the reason as held_reason.
  assert.equal(heldToExpiry({ held_expected_pnl: -75, held_reason: "held to expiry at max loss" }).reason, "held to expiry at max loss");
  // Next morning: booked as settled, the held fields stay.
  assert.equal(heldToExpiry({ status: "settled", held_expected_pnl: -4226 }).settled, true);
  // XSP's generic "expiry_pending" (no held fields) and a real error are not held.
  assert.equal(heldToExpiry({ status: "expiry_pending" }), null);
  assert.equal(heldToExpiry({ status: "error", reason: "position still open after the close" }), null);
  assert.equal(heldToExpiry(null), null);
  assert.equal(sessionDayLabel("2026-12-15"), "Tue, Dec 15");
  assert.equal(sessionDayLabel(null), null);
  assert.equal(sessionDayLabel("Dec 15"), null);
});

test("a provisionally booked max loss is today's P&L, marked, never added to the estimate", () => {
  // QQQ held to expiry, after 16:05: the live row books the max loss provisionally.
  const qqq = todayPnl({ realized_pnl: -4226.31, unrealized_pnl: 0, expiry_unconfirmed: true, pnl_status: "provisional" });
  assert.equal(qqq.value, -4226.31);
  assert.equal(qqq.provisional, true);
  assert.equal(qqq.pending, false);
  // Next morning: confirmed, pnl_status gone, the figure replaces the provisional one.
  const booked = todayPnl({ realized_pnl: -4231.0, unrealized_pnl: 0 });
  assert.equal(booked.provisional, false);
  assert.equal(booked.value, -4231.0);
  // Without a live row, the session block's provisional realized is used and marked.
  assert.equal(todayPnl(undefined, -4226.31, true).provisional, true);
  assert.equal(todayPnl(undefined, null, true).provisional, false);
  // The provisional part of a combined total.
  const xsp = todayPnl({ realized_pnl: 4535.4, unrealized_pnl: 0 });
  assert.equal(provisionalPart([qqq, xsp]), -4226.31);
  assert.equal(provisionalPart([xsp]), null);
  assert.equal(isProvisional({ pnl_status: "provisional" }), true);
  assert.equal(isProvisional({ status: "expiry_pending" }), false);
  // A provisional flag without a figure (shares delivered: realized null) isn't counted.
  assert.equal(todayPnl({ realized_pnl: null, unrealized_pnl: 0, pnl_status: "provisional", expiry_unconfirmed: true }).provisional, false);
});

test("hold-to-expiry outcome kinds (ADR-0022): otm, itm and pin", () => {
  const otm = heldToExpiry({ status: "expiry_pending", held_kind: "otm", held_expected_pnl: 2079, pnl_status: "provisional" });
  assert.equal(otm.kind, "otm");
  assert.equal(otm.expectedPnl, 2079);
  const itm = heldToExpiry({ status: "expiry_pending", held_kind: "itm", held_expected_pnl: -4226 });
  assert.equal(itm.kind, "itm");
  // A pin day has no figure until the broker reports assignment, but is still held.
  const pin = heldToExpiry({ status: "expiry_pending", held_kind: "pin", held_expected_pnl: null, held_reason: "pin day" });
  assert.equal(pin.kind, "pin");
  assert.equal(pin.expectedPnl, null);
  // Older rows (before held_kind) were always max-loss days.
  assert.equal(heldToExpiry({ held_expected_pnl: -4226 }).kind, "itm");
  // Alpaca closed the short leg; the long expires OTM: held, no provisional figure.
  const oneLeg = heldToExpiry({ status: "expiry_pending", held_kind: "one_leg", held_expected_pnl: null });
  assert.equal(oneLeg.kind, "one_leg");
  assert.equal(oneLeg.expectedPnl, null);
  assert.equal(heldToExpiry({ held_kind: "unknown" }), null);
  assert.equal(heldToExpiry({ status: "expiry_pending" }), null);
});

test("strategy notices drive the app-wide banner, red for warnings, gone when empty", () => {
  assert.deepEqual(strategyNotices(null), []);
  assert.deepEqual(strategyNotices({ notices: [] }), []);
  const list = strategyNotices({ notices: [
    { strategy_key: "qqq_credit_spread", kind: "delivered_shares", level: "warn",
      text: "QQQ shares open: short 6,300 since Dec 16. They can reduce XSP's buying power.", data: { lots: [] } },
    { strategy_key: "xsp_iron_fly", kind: "note", level: "info", text: "  Settlement pending  " },
    { strategy_key: "x", kind: "empty", level: "warn", text: "" },
  ] });
  assert.equal(list.length, 2);
  assert.equal(list[0].level, "warn");
  assert.equal(list[0].key, "qqq_credit_spread:delivered_shares:0");
  assert.match(list[0].text, /XSP's buying power/);
  assert.equal(list[1].level, "info");
  assert.equal(list[1].text, "Settlement pending");
  assert.equal(strategyNotices({ notices: [{ text: "x", level: "loud" }] })[0].level, "info");
});

test("a strategy held to expiry shows its expiry, not an exit, on the session rail", () => {
  const entry = { kind: "entry", label: "Sell the first-hour spread", at: "2026-12-17T10:30:00-05:00" };
  // PR A's final shape: kind "exit", label "Holds to expiry", at the close.
  assert.deepEqual(scheduledMinutes([entry, { kind: "exit", label: "Holds to expiry", at: "2026-12-17T16:00:00-05:00" }]),
    { entry: 630, exit: 960, exitLabel: "Expiry" });
  // The iron fly's "Hold to expiration" reads the same way.
  assert.equal(scheduledMinutes([entry, { kind: "exit", label: "Hold to expiration", at: "2026-12-17T16:00:00-05:00" }]).exitLabel, "Expiry");
  // Fallback: an "expiry" item when there is no exit.
  assert.equal(scheduledMinutes([entry, { kind: "expiry", at: "2026-12-17T16:00:00-05:00" }]).exitLabel, "Expiry");
  // A timed exit keeps the default label.
  assert.equal(scheduledMinutes([entry, { kind: "exit", label: "Flat exit", at: "2026-12-17T15:50:00-05:00" }]).exitLabel, undefined);
});

test("the hold_to_expiry flag decides the expiry label; the label is only a fallback", () => {
  const entry = { kind: "entry", label: "Sell", at: "2026-12-17T10:30:00-05:00" };
  const at = "2026-12-17T16:00:00-05:00";
  // Flag true with an unrelated label: Expiry.
  assert.equal(scheduledMinutes([entry, { kind: "exit", label: "Close", at, hold_to_expiry: true }]).exitLabel, "Expiry");
  // Flag false wins over a matching label: no Expiry.
  assert.equal(scheduledMinutes([entry, { kind: "exit", label: "Holds to expiry", at, hold_to_expiry: false }]).exitLabel,
    undefined);
  // No flag (an older server): the label match still applies.
  assert.equal(scheduledMinutes([entry, { kind: "exit", label: "Holds to expiry", at }]).exitLabel, "Expiry");
  // No flag and no exit: the "expiry" kind fallback still applies.
  assert.equal(scheduledMinutes([entry, { kind: "expiry", at }]).exitLabel, "Expiry");
});

test("account MTD/YTD add up the trading strategies' own figures and count gaps", async () => {
  const { accountPeriods } = await import("./strategyData.js");
  const out = accountPeriods([
    { key: "a", ready: true, month_pnl: 100.5, year_pnl: 900 },
    { key: "b", ready: true, month_pnl: -40, year_pnl: 60 },
    { key: "soon", ready: false, month_pnl: 999, year_pnl: 999 },
  ]);
  assert.deepEqual(out, { month: 60.5, year: 960, missing: 0 });
  const gap = accountPeriods([{ ready: true, month_pnl: 5, year_pnl: 5 }, { ready: true, month_pnl: null, year_pnl: null }]);
  assert.deepEqual(gap, { month: 5, year: 5, missing: 1 });
  assert.deepEqual(accountPeriods([]), { month: null, year: null, missing: 0 });
});

test("list cap line: per day, 0 as no new entries, none when uncapped", async () => {
  const { capLine } = await import("./strategyData.js");
  assert.equal(capLine(1, "fly"), "1 fly/day");
  assert.equal(capLine(3, "fly"), "3 flies/day");
  assert.equal(capLine(2, "spread"), "2 spreads/day");
  assert.equal(capLine(0, "spread"), "No new entries");
  assert.equal(capLine(null, "fly"), null);
  assert.equal(capLine(1.5, "fly"), null);
});

test("a result nobody knows yet is unknown, not $0; a known or provisional one stays", async () => {
  const { resultOpen, withoutOpenResults } = await import("./strategyData.js");
  const one = { held_kind: "one_leg", held_expected_pnl: null, realized_pnl: 0 };
  assert.equal(resultOpen(one), true);
  assert.equal(resultOpen({ ...one, held_kind: "pin" }), true);
  for (const s of [null, {}, { ...one, status: "settled" }, { ...one, pnl_status: "provisional" }, { held_kind: "otm", held_expected_pnl: 10.92 }]) assert.equal(resultOpen(s), false);
  const rows = { a: { realized_pnl: 0, unrealized_pnl: 0, fees: 0 }, b: { realized_pnl: 5, unrealized_pnl: 0 }, c: null };
  const list = [{ key: "a", session: one }, { key: "b", session: {} }, { key: "c", session: one }];
  assert.deepEqual(withoutOpenResults(rows, list), { a: { realized_pnl: null, unrealized_pnl: null, fees: 0 }, b: rows.b, c: null });
  assert.equal(withoutOpenResults(rows, [list[1]]), rows);
  // The server says so itself: one note ("1 trade, price unknown"), not "partial" as well.
  const { missingFigures, todayTotals } = await import("./positionsData.js");
  const said = { a: { realized_pnl: null, unrealized_pnl: 0, unpriced_count: 1 }, b: rows.b };
  assert.deepEqual(withoutOpenResults(said, list), said);
  assert.equal(missingFigures(withoutOpenResults(said, list), ["a", "b"]), 0);
  assert.equal(missingFigures(withoutOpenResults(rows, list), ["a", "b"]), 1);
  assert.deepEqual(todayTotals(said), { realized: 5, open: 0, total: 5 });
  assert.equal(withoutOpenResults(undefined, list), undefined);
});
