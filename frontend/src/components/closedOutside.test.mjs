import assert from "node:assert/strict";
import test from "node:test";

import { closedOutside, closedOutsideText, hasUnbooked, openText, tradeStatus } from "./closedOutside.js";
import { closeByHand } from "./strategySwitch.js";

const waiting = { closed_outside: true, closed_outside_booked: false }, booked = { closed_outside: true };

test("closed at Alpaca: waiting only while the server says it isn't booked", () => {
  assert.equal(closedOutside(waiting), "waiting");
  assert.equal(closedOutside(booked), "booked");
  assert.equal(closedOutside({ ...booked, closed_outside_booked: true }), "booked");
  for (const row of [null, undefined, {}, { closed_outside: false }, { closed_outside_booked: false }]) {
    assert.equal(closedOutside(row), null);
    assert.equal(closedOutsideText(row, 2), null);
  }
});

test("the words: no figure while it isn't booked, and what is still held stays said", () => {
  assert.match(closedOutsideText(waiting, 0), /^Closed at Alpaca, not booked yet\. The result isn't known\..*about five minutes while the app is running; a part or one leg isn't booked by itself\.$/);
  // One leg left, or both legs of a spread that may be gone: true for either.
  for (const legs of [1, 2, 4]) assert.match(closedOutsideText(waiting, legs), /^Closed at Alpaca, all or a part of it; not booked yet\..*may no longer be held: check Alpaca before you close anything\.$/);
  for (const legs of [0, 1, 2, undefined]) for (const row of [waiting, booked]) assert.doesNotMatch(closedOutsideText(row, legs), /still held|holds/);
  assert.match(closedOutsideText(booked, 0), /^Closed at Alpaca, and booked/);
});

test("how to close it: booking is promised for the two QQQ strategies only", () => {
  for (const key of ["qqq_credit_spread", "qqq_range_edge"]) for (const state of ["running", "managing_exits"]) {
    const text = closeByHand({ key, controls: { state } });
    assert.match(text, /all its legs together at Alpaca\. The app books that within about five minutes while it is running\. If you close only a part/);
    assert.equal(/press Pause/.test(text), state === "running");
    assert.doesNotMatch(text, /doesn't notice/);
  }
  for (const s of [{ key: "xsp_iron_fly" }, {}, null]) {
    assert.match(closeByHand(s), /doesn't notice that yet.*wrong until it's corrected/);
    assert.doesNotMatch(closeByHand(s), /five minutes/);
  }
});

test("Journal: trades of a day that isn't booked aren't called open", () => {
  const split = (key, n) => ({ key, unpriced_count: n });
  const qqq = { strategy_key: "qqq_credit_spread", status: "open" }, edge = { strategy_key: "qqq_range_edge", status: "open" };
  const day = { by_strategy: [split("qqq_credit_spread", 1), split("qqq_range_edge", 0)], trades: [qqq, edge], open_count: 4 };
  assert.equal(tradeStatus(qqq, day), "not booked");
  assert.equal(tradeStatus(edge, day), "open", "the other strategy's trade is still held");
  assert.equal(tradeStatus({ ...qqq, status: "closed" }, day), "closed");
  assert.equal(hasUnbooked(day), true);
  assert.equal(openText(day), "4 open or not booked");
  assert.equal(openText({ open_count: 2, by_strategy: [split("qqq_credit_spread", 1)] }), "2 not booked");
  // The other one is held and isn't in the list: its two legs must not be called not booked.
  assert.equal(openText({ open_count: 4, by_strategy: [split("qqq_credit_spread", 1)] }), "4 open or not booked");
  // Held as usual, another strategy's unknown price, an older server, nothing open.
  assert.equal(openText({ open_count: 2, by_strategy: [split("qqq_credit_spread", 0)] }), "2 open");
  assert.equal(openText({ open_count: 4, by_strategy: [split("xsp_iron_fly", 1)] }), "4 open");
  assert.equal(openText({ open_count: 2 }), "2 open");
  assert.equal(openText({ open_count: 0, by_strategy: [split("qqq_credit_spread", 1)] }), null);
  assert.equal(hasUnbooked({ trades: [qqq] }), false);
});
