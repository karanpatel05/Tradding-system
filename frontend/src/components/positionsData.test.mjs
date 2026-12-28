import assert from "node:assert/strict";
import test from "node:test";

import { brokerWarning, missingFigures, missingOpen, nyDate, orderRows, stopState, stopStatus, stopsBySymbol, todayTotals } from "./positionsData.js";
import { countedRows, countedStrategies } from "./rangeEdge.js";
import { accountPeriods } from "./strategyData.js";

test("broker stop status words follow BACKEND's mapping", () => {
  for (const s of ["working", "new", "accepted"]) assert.equal(stopStatus(s), "working");
  // Sent but state unknown: never shown as protecting the leg.
  assert.deepEqual(stopState("unresolved"), { text: "unconfirmed", warn: true });
  assert.deepEqual(stopState("partially_filled"), { text: "triggered (part)", warn: true });
  assert.deepEqual(stopState("weird_new_status"), { text: "weird_new_status", warn: true });
  assert.equal(stopState("working").warn, false);
  assert.equal(stopStatus("filled"), "triggered");
  assert.equal(stopStatus("canceled"), "cancelled");
  assert.equal(stopStatus("expired"), "cancelled");
  assert.equal(stopStatus("rejected"), "rejected");
  assert.equal(stopStatus(undefined), "unknown");
});

test("stops come from today's session only, keyed by leg symbol", () => {
  const payload = { sessions: [
    { date: "2026-12-23", legs: [
      { symbol: "XSP261223P00589000", action: "SELL", broker_stop: { stop_price: 14.1, status: "working" } },
      { symbol: "XSP261223P00579000", action: "BUY" },
      { symbol: "XSP261223C00589000", action: "SELL", broker_stop: { stop_price: 14.04, status: "filled" } },
    ] },
    { date: "2026-12-22", legs: [{ symbol: "OLD", broker_stop: { stop_price: 1, status: "working" } }] },
  ] };
  assert.deepEqual(stopsBySymbol(payload, "2026-12-23"), {
    XSP261223P00589000: { text: "stop $14.10 · working", warn: false },
    XSP261223C00589000: { text: "stop $14.04 · triggered", warn: false },
  });
  assert.deepEqual(stopsBySymbol(payload, "2026-12-24"), {});
  assert.deepEqual(stopsBySymbol(null), {});
});

test("today's account totals add the strategies' realized and open P&L", () => {
  assert.deepEqual(todayTotals({ a: { realized_pnl: 224.6, unrealized_pnl: 0 }, b: { realized_pnl: 0, unrealized_pnl: 188 } }),
    { realized: 224.6, open: 188, total: 412.6 });
  assert.deepEqual(todayTotals({}), { realized: null, open: null, total: null });
  assert.deepEqual(todayTotals({ a: null, b: { unrealized_pnl: -5.004 } }), { realized: null, open: -5, total: -5 });
  // One leg left of a trade that was closed at Alpaca: its open figure isn't the day's result.
  const left = { closed_outside: true, closed_outside_booked: false, realized_pnl: null, unrealized_pnl: -40 };
  assert.deepEqual(todayTotals({ a: left, b: { realized_pnl: 0, unrealized_pnl: 4 } }), { realized: 0, open: -36, total: 4 });
  assert.deepEqual(todayTotals({ a: left }), { realized: null, open: -40, total: null });
  // The leg that is left has no price either: "price unknown" once, and the open sum is partial.
  const rows = { a: { ...left, unrealized_pnl: null, unpriced_count: 1 }, b: { realized_pnl: 0, unrealized_pnl: 4 } };
  assert.deepEqual(todayTotals(rows), { realized: 0, open: 4, total: 4 });
  assert.deepEqual([missingFigures(rows, ["a", "b"]), missingOpen(rows, ["a", "b"])], [0, 1]);
  // Known result, unknown open figure, or no row at all: still missing from both.
  for (const bad of [{ realized_pnl: 5, unrealized_pnl: null, unpriced_count: 1 }, { realized_pnl: null, unrealized_pnl: 0 }, undefined])
    assert.equal(missingFigures({ a: bad }, ["a"]), 1);
});

test("orders: newest first, ET time, price text", () => {
  const rows = orderRows({ date: "2026-12-23", orders: [
    { at: "2026-12-23T15:00:12Z", strategy_key: "xsp_iron_fly", label: "iron fly open", qty: 1, price: 18.4, status: "filled" },
    { at: "2026-12-23T15:31:02Z", strategy_key: "qqq_credit_spread", label: "spread open", qty: 2, filled_qty: 1, price: null, status: "partially_filled" },
    { at: "2026-12-23T15:20:00Z", strategy_key: "xsp_iron_fly", label: "stop", qty: 1, filled_qty: 0, price: 14.1, price_kind: "stop", status: "new" },
  ] });
  assert.equal(rows[0].label, "spread open");
  assert.equal(rows[0].qtyText, "1 of 2");
  assert.equal(rows[1].priceText, "$14.10 stop");
  assert.equal(rows[0].time, "10:31:02");
  assert.equal(rows[0].priceText, "—");
  assert.equal(rows[2].priceText, "$18.40");
  assert.deepEqual(orderRows(undefined), []);
  assert.equal(orderRows([{ at: "2026-12-23T15:00:00Z", qty: 1, price: 1, price_kind: "fill" }])[0].priceText, "$1.00");
});

test("nyDate is the New York calendar date", () => {
  assert.equal(nyDate(new Date("2026-12-24T03:00:00Z")), "2026-12-23");
});

test("Alpaca unreadable: the page says its positions are only the app's records", () => {
  assert.match(brokerWarning(null, "Alpaca not connected.", []), /^Alpaca can't be read right now \(Alpaca not connected\)\..*check Alpaca\.$/);
  // Only the orders read failed: still warns, without a made-up reason.
  assert.match(brokerWarning([], null, "error"), /^Alpaca can't be read right now\. Positions here/);
  // Loading, read fine, or a server with no orders route: no alarm.
  for (const [p, o] of [[undefined, undefined], [[], []], [[{ symbol: "QQQ" }], null]]) assert.equal(brokerWarning(p, null, o), null);
  // Read fine, but a position is left out: the server's own sentence, with or without rows.
  for (const p of [[], [{ symbol: "SPY" }]]) assert.equal(brokerWarning(p, "Not shown, because they differ.", []), "Not shown, because they differ.");
});

test("a strategy without complete figures is counted, not silently left out of the totals", () => {
  const ok = { realized_pnl: 0, unrealized_pnl: 0 };
  assert.equal(missingFigures({ a: ok, b: ok }, ["a", "b"]), 0);
  assert.equal(missingFigures({ a: ok, b: null }, ["a", "b"]), 1);
  assert.equal(missingFigures({ a: ok, b: { realized_pnl: 5, unrealized_pnl: null } }, ["a", "b"]), 1);
  assert.equal(missingFigures({ a: ok }, ["a", "b"]), 1);
  assert.equal(missingFigures(undefined, []), 0);
});

test("a listed strategy that can't trade changes no total, blank or 'partial'", () => {
  const edge = { key: "qqq_range_edge", ready: true, month_pnl: 0, year_pnl: 0, controls: { state: "blocked", running: false, blocked_reason: "Not finished" } };
  const zeros = { positions: [], closed_positions: [], realized_pnl: 0, unrealized_pnl: 0 };
  const strategies = ["qqq", "xsp"].map((key) => ({ key, controls: { state: "running", running: true } }));
  const some = { realized_pnl: 41.36, unrealized_pnl: -12.5 };
  for (const rows of [
    { qqq: { realized_pnl: 0, unrealized_pnl: 0 }, xsp: { realized_pnl: 0, unrealized_pnl: 0 } },
    { qqq: some, xsp: { realized_pnl: 0, unrealized_pnl: 0 } },
    { qqq: { realized_pnl: null, unrealized_pnl: null }, xsp: some },
    { qqq: null, xsp: some },
    { qqq: null, xsp: null }, // nothing readable: still blank, not $0.00
  ]) {
    const all = [...strategies, edge];
    const seen = countedRows({ ...rows, qqq_range_edge: zeros }, all);
    assert.deepEqual(todayTotals(seen), todayTotals(rows));
    assert.equal(missingFigures(seen, countedStrategies(all).map((s) => s.key)), missingFigures(rows, ["qqq", "xsp"]));
  }
  assert.equal(countedRows(undefined, [edge]), undefined);
  const unread = [{ key: "qqq_credit_spread", ready: true, month_pnl: null, year_pnl: null }];
  assert.deepEqual(accountPeriods(countedStrategies([...unread, edge])), accountPeriods(unread));
  // Once it can trade, it counts like the others.
  assert.equal(countedStrategies([{ ...edge, controls: { state: "paused", running: false } }]).length, 1);
});
