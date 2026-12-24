import assert from "node:assert/strict";
import test from "node:test";

import { nyDate, orderRows, stopStatus, stopsBySymbol, todayTotals } from "./positionsData.js";

test("broker stop status words follow BACKEND's mapping", () => {
  for (const s of ["working", "unresolved", "new", "accepted"]) assert.equal(stopStatus(s), "working");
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
    XSP261223P00589000: "stop $14.10 · working",
    XSP261223C00589000: "stop $14.04 · triggered",
  });
  assert.deepEqual(stopsBySymbol(payload, "2026-12-24"), {});
  assert.deepEqual(stopsBySymbol(null), {});
});

test("today's account totals add the strategies' realized and open P&L", () => {
  assert.deepEqual(todayTotals({ a: { realized_pnl: 224.6, unrealized_pnl: 0 }, b: { realized_pnl: 0, unrealized_pnl: 188 } }),
    { realized: 224.6, open: 188, total: 412.6 });
  assert.deepEqual(todayTotals({}), { realized: null, open: null, total: null });
  assert.deepEqual(todayTotals({ a: null, b: { unrealized_pnl: -5.004 } }), { realized: null, open: -5, total: -5 });
});

test("orders: newest first, ET time, price text", () => {
  const rows = orderRows([
    { at: "2026-12-23T15:00:12Z", strategy_key: "xsp_iron_fly", label: "iron fly open", qty: 1, price: 18.4, status: "filled" },
    { at: "2026-12-23T15:31:02Z", strategy_key: "qqq_credit_spread", label: "credit spread open", qty: 1, price: null, status: "working" },
  ]);
  assert.equal(rows[0].label, "credit spread open");
  assert.equal(rows[0].time, "10:31:02");
  assert.equal(rows[0].priceText, "—");
  assert.equal(rows[1].priceText, "$18.40");
  assert.deepEqual(orderRows(undefined), []);
});

test("nyDate is the New York calendar date", () => {
  assert.equal(nyDate(new Date("2026-12-24T03:00:00Z")), "2026-12-23");
});
