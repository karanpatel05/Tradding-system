import assert from "node:assert/strict";
import test from "node:test";

import { accountModeOf, brokerLabel, brokerStatus, isLive, modeBadge, pageTitle, realMoneyWarning } from "./accountMode.js";

test("the account mode is live only when /health says so; anything else is paper", () => {
  assert.equal(accountModeOf({ mode: "live" }), "live");
  assert.equal(accountModeOf({ mode: "paper" }), "paper");
  // An older server without the field, a failed read, or an unknown value: paper.
  assert.equal(accountModeOf({ broker: "alpaca-paper" }), "paper");
  assert.equal(accountModeOf(null), "paper");
  assert.equal(accountModeOf({ mode: "LIVE" }), "paper");
  assert.equal(accountModeOf({ mode: "invalid" }), "invalid");
  assert.equal(isLive("invalid"), false);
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
  // Live-mode status reporting its mode and host_ok ("paper" is just "is the paper host").
  assert.deepEqual(brokerStatus({ status: "ok", mode: "live", host_ok: true, paper: false }, "live"), { tone: "live", text: "Alpaca live · ok" });
  assert.deepEqual(brokerStatus({ status: "ok", mode: "live", host_ok: false, paper: false }, "live"), { tone: "down", text: "Alpaca · writes locked" });
  // Without host_ok, a status mode that disagrees with /health locks writes.
  assert.deepEqual(brokerStatus({ status: "ok", mode: "paper" }, "live"), { tone: "down", text: "Alpaca · writes locked" });
});

test("the toolbar badge: LIVE real money, trading off, keys missing, invalid mode, PAPER", () => {
  assert.deepEqual(modeBadge({ mode: "live", trader: true, live_keys_set: true }).text, "LIVE — real money");
  const off = modeBadge({ mode: "live", trader: false, trader_reason: "options level too low" });
  assert.equal(off.text, "LIVE — trading off");
  assert.match(off.title, /options level too low/);
  assert.equal(modeBadge({ mode: "live", trader: true, live_keys_set: false }).text, "LIVE — keys missing");
  assert.equal(modeBadge({ mode: "invalid", trader: false }).text, "Mode invalid — trading off");
  assert.equal(modeBadge({ mode: "invalid" }).tone, "live");
  assert.deepEqual(modeBadge({ mode: "paper", trader: true }), { tone: "paper", text: "PAPER", title: "Orders go to the Alpaca paper account" });
  assert.equal(modeBadge(null).text, "PAPER");
});
