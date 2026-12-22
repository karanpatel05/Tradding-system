import assert from "node:assert/strict";
import test from "node:test";

import { accountModeOf, brokerLabel, brokerStatus, isLive, pageTitle, realMoneyWarning } from "./accountMode.js";

test("the account mode is live only when /health says so; anything else is paper", () => {
  assert.equal(accountModeOf({ mode: "live" }), "live");
  assert.equal(accountModeOf({ mode: "paper" }), "paper");
  // An older server without the field, a failed read, or an unknown value: paper.
  assert.equal(accountModeOf({ broker: "alpaca-paper" }), "paper");
  assert.equal(accountModeOf(null), "paper");
  assert.equal(accountModeOf({ mode: "LIVE" }), "paper");
  assert.equal(isLive("live"), true);
  assert.equal(isLive("paper"), false);
});

test("labels, title and the real-money warning follow the mode", () => {
  assert.equal(brokerLabel("live"), "Alpaca live");
  assert.equal(brokerLabel("paper"), "Alpaca paper");
  assert.equal(pageTitle("live"), "LIVE · Trading System");
  assert.equal(pageTitle("paper"), "Trading System");
  assert.equal(realMoneyWarning("paper", "close every app position at market"), null);
  assert.equal(realMoneyWarning("live", "close every app position at market"),
    "Real money: this will close every app position at market on the live Alpaca account.");
});

test("the broker chip reads the status mode, and locks writes when it doesn't match", () => {
  assert.deepEqual(brokerStatus(null, "paper"), { tone: "idle", text: "…" });
  // Older status (paper flag only).
  assert.deepEqual(brokerStatus({ status: "ok", paper: true }, "paper"), { tone: "live", text: "Alpaca paper · ok" });
  assert.deepEqual(brokerStatus({ status: "error", paper: true }, "paper"), { tone: "down", text: "Alpaca paper · not connected" });
  assert.deepEqual(brokerStatus({ status: "ok", paper: false }, "paper"), { tone: "down", text: "Alpaca · writes locked" });
  // Live-mode status reporting its mode.
  assert.deepEqual(brokerStatus({ status: "ok", mode: "live", paper: false }, "live"), { tone: "live", text: "Alpaca live · ok" });
  // The status and /health disagree: writes are locked.
  assert.deepEqual(brokerStatus({ status: "ok", mode: "paper" }, "live"), { tone: "down", text: "Alpaca · writes locked" });
});
