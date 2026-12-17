import assert from "node:assert/strict";
import test from "node:test";
import { exitLabel, legLabel, legPnl, netCredit, qqqExitLabel, reasonLabel } from "./backtestTradeDetail.js";

const legs = [
  { role: "short_call", action: "sell", right: "C", strike: 500, entry: 1.0, exit: 1.7, exit_method: "stop" },
  { role: "long_call", action: "buy", right: "C", strike: 510, entry: 0.2, exit: 0, exit_method: "expiry" },
  { role: "short_put", action: "sell", right: "P", strike: 500, entry: 1.5, exit: 0, exit_method: "expiry" },
  { role: "long_put", action: "buy", right: "P", strike: 490, entry: 0.1, exit: 0, exit_method: "expiry" },
];

test("labels legs and exits in plain words", () => {
  assert.deepEqual(legs.map(legLabel), ["Sell 500 call", "Buy 510 call", "Sell 500 put", "Buy 490 put"]);
  assert.deepEqual(legs.map(exitLabel), ["Stopped", "Expired worthless", "Expired worthless", "Expired worthless"]);
  assert.equal(exitLabel({ exit_method: "expiry", exit: 3.25 }), "Expired in the money");
  assert.equal(legLabel({ action: "sell", right: "P", strike: 485.5 }), "Sell 485.50 put");
});

test("net credit and leg P&L add up to the day's gross at cent precision", () => {
  assert.equal(netCredit(legs), 2.2);
  assert.deepEqual(legs.map(legPnl), [-70, -20, 150, -10]);
  assert.equal(legs.map(legPnl).reduce((a, b) => a + b, 0), 50);
  // Float inputs that would drift if summed directly.
  assert.equal(netCredit([{ action: "sell", entry: 0.1 }, { action: "sell", entry: 0.2 }]), 0.3);
});

test("QQQ exits and skip reasons read as words", () => {
  assert.equal(qqqExitLabel("bar"), "15:50 ET close");
  assert.equal(qqqExitLabel("intrinsic"), "Intrinsic value");
  // Hold-to-expiry series (ADR-0022, #157).
  assert.equal(qqqExitLabel("expiry"), "Held to expiry");
  assert.equal(qqqExitLabel("expiry_pin"), "Pin day: held, assigned at the 16:00 close");
  assert.equal(qqqExitLabel(null), "—");
  assert.equal(reasonLabel("missing_paired_entry"), "Missing paired entry");
  assert.equal(reasonLabel(null), "");
});
