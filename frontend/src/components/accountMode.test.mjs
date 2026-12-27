import assert from "node:assert/strict";
import test from "node:test";

import {
  accountModeOf, brokerLabel, brokerStatus, isLive, liveOrdersOf, modeBadge, needsRealMoneyCare, pageTitle, realMoneyWarning,
} from "./accountMode.js";

test("only an explicit paper is paper; anything unreadable is unknown (fail safe)", () => {
  assert.equal(accountModeOf({ mode: "live" }), "live");
  assert.equal(accountModeOf({ mode: "paper" }), "paper");
  assert.equal(accountModeOf({ mode: "invalid" }), "invalid");
  // No answer yet / a failed read (null), a 401 error object, a missing field, an odd value.
  assert.equal(accountModeOf(null), "unknown");
  assert.equal(accountModeOf(undefined), "unknown");
  assert.equal(accountModeOf({ status: 401, message: "Not authenticated" }), "unknown");
  assert.equal(accountModeOf({ broker: "alpaca-paper" }), "unknown");
  assert.equal(accountModeOf({ mode: "LIVE" }), "unknown");
  assert.equal(isLive("unknown"), false);
});

test("real-money safeguards stay on unless the server said paper", () => {
  assert.equal(needsRealMoneyCare("paper"), false);
  for (const mode of ["live", "unknown", "invalid"]) assert.equal(needsRealMoneyCare(mode), true);
  assert.equal(realMoneyWarning("paper", "close every app position at market"), null);
  assert.equal(realMoneyWarning("live", "close every app position at market"),
    "Real money: this will close every app position at market on the live Alpaca account.");
  // Unknown (null, a 401, an error, a missing field): the warning is still shown.
  for (const status of [null, { status: 401 }, new Error("boom"), { broker: "alpaca-live" }]) {
    assert.match(realMoneyWarning(accountModeOf(status), "close every app position at market"), /Account mode unknown/);
  }
});

test("labels and title follow the mode, and flag an unknown one", () => {
  assert.equal(brokerLabel("live"), "Alpaca live");
  assert.equal(brokerLabel("paper"), "Alpaca paper");
  assert.equal(brokerLabel("unknown"), "Alpaca");
  assert.equal(pageTitle("live"), "LIVE · KESHA Capitals");
  assert.equal(pageTitle("paper"), "KESHA Capitals");
  assert.equal(pageTitle("unknown"), "MODE? · KESHA Capitals");
});

test("the toolbar badge: LIVE, trading off, keys missing, invalid, unknown, PAPER", () => {
  assert.equal(modeBadge({ mode: "live", trader: true, live_keys_set: true }).text, "LIVE — real money");
  const off = modeBadge({ mode: "live", trader: false, trader_reason: "options level too low" });
  assert.equal(off.text, "LIVE — trading off");
  assert.match(off.title, /options level too low/);
  assert.equal(modeBadge({ mode: "live", trader: true, live_keys_set: false }).text, "LIVE — keys missing");
  assert.equal(modeBadge({ mode: "invalid", trader: false }).text, "Mode invalid — trading off");
  assert.deepEqual(modeBadge(null), modeBadge({ status: 401 }));
  assert.equal(modeBadge(null).text, "Mode unknown");
  assert.equal(modeBadge(null).tone, "unknown");
  assert.deepEqual(modeBadge({ mode: "paper", trader: true }), { tone: "paper", text: "PAPER", title: "Orders go to the Alpaca paper account" });
});

test("trading off: the badge gives the server's reason, in live and in paper", () => {
  const trader_reason = "this process can't send orders: it was not started as the live service";
  for (const [mode, text] of [["live", "LIVE — trading off"], ["paper", "PAPER — trading off"]]) {
    const b = modeBadge({ mode, trader: false, trader_reason });
    assert.equal(b.text, text);
    assert.equal(b.title, `Not trading: ${trader_reason}`);
    // No reason from the server: no invented cause, and never "orders go to…".
    assert.equal(modeBadge({ mode, trader: false }).title, "Not trading");
  }
});

test("the broker chip reads the status mode and host_ok, locking writes on a mismatch", () => {
  assert.deepEqual(brokerStatus(null, "paper"), { tone: "idle", text: "…" });
  assert.deepEqual(brokerStatus({ status: "ok", paper: true }, "paper"), { tone: "live", text: "Alpaca paper · ok" });
  assert.deepEqual(brokerStatus({ status: "error", paper: true }, "paper"), { tone: "down", text: "Alpaca paper · not connected" });
  assert.deepEqual(brokerStatus({ status: "ok", paper: false }, "paper"), { tone: "down", text: "Alpaca · writes locked" });
  assert.deepEqual(brokerStatus({ status: "ok", mode: "live", host_ok: true, paper: false }, "live"), { tone: "live", text: "Alpaca live · ok" });
  assert.deepEqual(brokerStatus({ status: "ok", mode: "live", host_ok: false, paper: false }, "live"), { tone: "down", text: "Alpaca · writes locked" });
  assert.deepEqual(brokerStatus({ status: "ok", mode: "paper" }, "live"), { tone: "down", text: "Alpaca · writes locked" });
});

test("order routing is unknown, not off, when the field is missing", () => {
  assert.equal(liveOrdersOf({ live_orders_enabled: true }), true);
  assert.equal(liveOrdersOf({ live_orders_enabled: false }), false);
  // ADR-0023's trimmed /health, a failed read, or a missing field.
  assert.equal(liveOrdersOf({ status: "ok", trader: true, settings_writable: true }), null);
  assert.equal(liveOrdersOf(null), null);
});
