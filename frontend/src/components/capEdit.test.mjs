import assert from "node:assert/strict";
import test from "node:test";

import { appliesText, capErrorText, capText, confirmText, parseCap } from "./capEdit.js";

test("cap text: units, singular, and 0 as no new entries", () => {
  assert.equal(capText(1, "flies per day"), "1 fly per day");
  assert.equal(capText(3, "flies per day"), "3 flies per day");
  assert.equal(capText(1, "spreads per day"), "1 spread per day");
  assert.equal(capText(0, "spreads per day"), "No new entries");
  assert.equal(capText(null, "spreads per day"), "—");
});

test("cap input: whole numbers of 0 or more, no ceiling", () => {
  assert.deepEqual(parseCap("0"), { value: 0 });
  assert.deepEqual(parseCap(" 250 "), { value: 250 });
  assert.ok(parseCap("").error);
  assert.ok(parseCap("-1").error);
  assert.ok(parseCap("1.5").error);
  assert.ok(parseCap("2e3").error);
  assert.ok(parseCap("99999999999999999999").error);
});

test("applies and the confirm step say when it takes effect and what it leaves alone", () => {
  assert.match(appliesText("today's entry"), /today's entry/);
  assert.match(appliesText("next entry"), /next entry/);
  // Also returned on weekends, holidays and after the close: never claim today's entry started.
  assert.doesNotMatch(appliesText("next entry"), /already started/);
  assert.match(appliesText("next entry"), /keeps its size/);
  assert.equal(appliesText(undefined), null);
  const lines = confirmText({ name: "XSP", cap: 1, next: 0, unit: "flies per day", applies: "next entry" });
  assert.match(lines[0], /from 1 fly per day to No new entries/);
  assert.match(lines[1], /closes nothing/);
  assert.match(lines[2], /next entry/);
});

test("cap errors: conflict, session, origin, server detail", () => {
  assert.match(capErrorText({ status: 409 }), /confirm again/);
  assert.match(capErrorText({ status: 401 }), /Log in/);
  assert.match(capErrorText({ status: 403 }), /origin/);
  assert.equal(capErrorText({ status: 400, message: "Caps are set from the dashboard in live mode only" }),
    "Caps are set from the dashboard in live mode only");
  assert.equal(capErrorText(null), null);
});

test("server times without an offset are read as UTC", async () => {
  const { serverTime } = await import("./capEdit.js");
  assert.equal(serverTime("2026-12-23T00:46:52.677014").toISOString(), "2026-12-23T00:46:52.677Z");
  assert.equal(serverTime("2026-12-23T00:46:52+00:00").toISOString(), "2026-12-23T00:46:52.000Z");
  assert.equal(serverTime("2026-12-22T19:46:52-05:00").toISOString(), "2026-12-23T00:46:52.000Z");
  assert.equal(serverTime(null), null);
  assert.equal(serverTime("nope"), null);
});
