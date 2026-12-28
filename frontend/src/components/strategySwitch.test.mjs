import assert from "node:assert/strict";
import test from "node:test";

import { CLOSE_BY_HAND, OFF_TEXT, STAYS_OPEN, switchModel } from "./strategySwitch.js";

const paused = { key: "x", name: "XSP 0DTE Iron Fly", ready: true,
  controls: { state: "paused", label: "Paused", running: false, can_start: true, can_pause: false } };
const running = { ...paused, controls: { state: "running", label: "Running", running: true, can_start: false, can_pause: true } };

test("turning ON in live (or unknown) mode needs the real-money confirm; paper doesn't", () => {
  const live = switchModel(paused, "live");
  assert.equal(live.on, false);
  assert.equal(live.enabled, true);
  assert.equal(live.confirm.realMoney, true);
  assert.equal(live.confirm.label, "Turn on (real money)");
  assert.match(live.confirm.lines[0], /Real money: this will turn on XSP 0DTE Iron Fly/);
  assert.equal(switchModel(paused, "unknown").confirm.realMoney, true);
  const paper = switchModel(paused, "paper");
  assert.equal(paper.confirm.realMoney, false);
  assert.equal(paper.confirm.label, "Turn on");
});

test("turning OFF is the existing pause: no new entries, positions managed as usual", () => {
  const m = switchModel(running, "live");
  assert.equal(m.on, true);
  assert.equal(m.enabled, true);
  assert.deepEqual(m.confirm, { lines: [OFF_TEXT, STAYS_OPEN, CLOSE_BY_HAND], label: "Pause", realMoney: false });
});

test("a blocked or external strategy's switch is disabled with the reason", () => {
  const blocked = { ...paused, controls: { state: "blocked", label: "Blocked", running: false, can_start: false, can_pause: false, blocked_reason: "Awaiting settlement" } };
  const m = switchModel(blocked, "live");
  assert.equal(m.enabled, false);
  assert.equal(m.title, "Awaiting settlement");
  const ext = { key: "q", name: "Q", ready: true, external_runner: true, running: false };
  assert.equal(switchModel(ext, "live").enabled, false);
  assert.equal(switchModel(null, "live").enabled, false);
});

test("one fund-basis wording and one 'on' rule", async () => {
  const { basisText, isOn } = await import("./strategySwitch.js");
  assert.equal(basisText("today"), "Today's 09:30 snapshot");
  assert.equal(basisText("projected"), "Projected at live equity");
  assert.equal(basisText(null), null);
  assert.equal(isOn({ controls: { running: true }, running: false }), true);
  assert.equal(isOn({ controls: { running: false }, running: true }), false);
  assert.equal(isOn({ controls: {}, running: true }), true); // controls without the flag fall back
  assert.equal(isOn({ running: false }), false);
});

test("the OFF text never promises a close (QQQ holds to expiry)", () => {
  assert.doesNotMatch(OFF_TEXT, /managed to close/);
  assert.match(OFF_TEXT, /^Stops new trades\. .*one order can still go through\. Check Alpaca\.$/);
  assert.match(STAYS_OPEN, /stays open.*holds to expiry/);
  assert.match(CLOSE_BY_HAND, /Pause first.*all its legs together.*wrong until it's corrected/);
});

test("a paused strategy isn't told to press Pause again, and a pause is never called 'off' while a trade is managed", async () => {
  const { closeByHand, closePosition, pausedText } = await import("./strategySwitch.js");
  const paused = { status: "exiting", controls: { state: "managing_exits", running: true } };
  for (const say of [closePosition, closeByHand]) {
    assert.match(say(running), /press Pause first/);
    assert.match(say(paused), /^It is paused\. To close/);
    assert.doesNotMatch(say(paused), /press Pause/);
  }
  assert.match(closeByHand(paused), /wrong until it's corrected/);
  assert.equal(pausedText({ status: "stopped" }), "paused");
  assert.match(pausedText({ status: "exiting" }), /^paused; an order on its way can still fill, and an open trade is still managed$/);
});
