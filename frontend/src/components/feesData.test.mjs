import assert from "node:assert/strict";
import test from "node:test";

import { feesText, reconciles, rowFees, totalFees } from "./feesData.js";

// Today's live QQQ trade: credit 0.31, close 0.90, 1 spread → gross −59.00, fees 0.16
// (4 fills × $0.04, estimated), net −59.16.
const qqq = { realized_pnl: -59.16, unrealized_pnl: 0, fees: 0.16, fees_status: "estimated", gross_realized: -59, fees_to_close_est: 0 };

test("the real QQQ day: gross − fees = net to the cent, marked (est.)", () => {
  const f = rowFees(qqq);
  assert.deepEqual(f, { gross: -59, fees: 0.16, net: -59.16, status: "estimated", toClose: 0 });
  assert.equal(reconciles(f), true);
  assert.equal(feesText(f.fees, f.status), "$0.16 (est.)");
  assert.equal(feesText(0.16, "actual"), "$0.16");
});

test("gross is always the existing net + fees, even if the server's gross disagrees", () => {
  assert.equal(rowFees({ ...qqq, gross_realized: undefined }).gross, -59);
  const off = rowFees({ ...qqq, gross_realized: -58.5 });
  assert.equal(off.gross, -59);
  assert.equal(reconciles(off), true);
});

test("unknown fees show nothing (never $0); totals need every row", () => {
  assert.equal(rowFees({ realized_pnl: -59.16 }), null);
  assert.equal(feesText(null), null);
  const xsp = { realized_pnl: 287.4, fees: 14.64, fees_status: "actual", gross_realized: 302.04 };
  const t = totalFees({ qqq_credit_spread: qqq, xsp_iron_fly: xsp });
  assert.deepEqual(t, { gross: 243.04, fees: 14.8, net: 228.24, status: "estimated" });
  assert.equal(reconciles(t), true);
  assert.equal(totalFees({ a: qqq, b: { realized_pnl: 5 } }), null);
  assert.equal(totalFees({}), null);
  assert.equal(totalFees({ a: { ...xsp } }).status, "actual");
});

test("a server mismatch is detectable", () => {
  assert.equal(reconciles({ gross: -59, fees: 0.16, net: -59.2 }), false);
});

test("period line and the Fees column switch", async () => {
  const { anyFees, periodFeesText } = await import("./feesData.js");
  const signed = (n) => (n < 0 ? "−$" : "+$") + Math.abs(n).toFixed(2);
  assert.equal(periodFeesText(0.16, -59, "estimated", signed), "Gross −$59.00 · fees $0.16 (est.)");
  assert.equal(periodFeesText(14.8, 243.04, "actual", signed), "Gross +$243.04 · fees $14.80");
  assert.equal(periodFeesText(null, -59, "estimated", signed), null);
  assert.equal(anyFees([{ pnl: 1 }, { pnl: 2, fees: 0 }]), true);
  assert.equal(anyFees([{ pnl: 1 }]), false);
  assert.equal(anyFees(undefined), false);
});

test("sessions: the estimate until Alpaca's actual books, then the actual and its net", async () => {
  const { sessionFees, firstNumber } = await import("./feesData.js");
  const est = sessionFees({ realized_pnl: -59.16, fees: 0.16, fees_status: "estimated", gross_pnl: -59 });
  assert.deepEqual(est, { fees: 0.16, net: -59.16, gross: -59, status: "estimated" });
  const act = sessionFees({ realized_pnl: -59.16, fees: 0.16, fees_actual: 0.2, realized_pnl_actual: -59.2, gross_pnl: -59 });
  assert.deepEqual(act, { fees: 0.2, net: -59.2, gross: -59, status: "actual" });
  assert.equal(sessionFees({ realized_pnl: 5 }), null);
  assert.equal(firstNumber(undefined, null, 3, 4), 3);
  assert.equal(firstNumber("1"), null);
});
