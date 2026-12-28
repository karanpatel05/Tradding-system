import assert from "node:assert/strict";
import test from "node:test";

import { pauseAll } from "./pauseAll.js";

const row = (key, state, running, more = {}) => ({ key, name: key.toUpperCase(), ready: true, controls: { state, running }, ...more });
const listOf = (...strategies) => async () => ({ strategies });

test("pauses each strategy that is on, once, and no other", async () => {
  const asked = [];
  const { rows } = await pauseAll({
    list: listOf(row("qqq", "running", true), row("xsp", "paused", false), row("fly", "managing_exits", true),
      row("edge", "blocked", false), row("old", "archived", true, { archived: true }), row("soon", "coming_soon", false, { ready: false }),
      row("ext", "external", true, { external_runner: true })),
    stop: async (key) => { asked.push(key); return { status: "stopped" }; },
  });
  assert.deepEqual(asked, ["qqq"]);
  assert.deepEqual(rows.map((r) => [r.key, r.ok, r.text]), [
    ["qqq", true, "Paused."], ["xsp", true, "Was already off."],
    ["fly", true, "Already paused. An order on its way can still fill, and an open trade is still managed."], ["edge", true, "Was already off."]]);
});

test("one that is only waiting to start after a restart is paused too: the saved status decides", async () => {
  const asked = [];
  const { rows } = await pauseAll({
    list: listOf(row("a", "paused", false, { status: "scanning" }), row("b", "paused", false, { status: "active" }),
      row("c", "paused", false, { status: "stopped" }), row("d", "paused", false, { status: "idle" })),
    stop: async (key) => { asked.push(key); return { status: "stopped" }; },
  });
  assert.deepEqual(asked, ["a", "b"]);
  assert.deepEqual(rows.map((r) => r.text), ["Paused.", "Paused.", "Was already off.", "Was already off."]);
});

test("one failure is said and doesn't stop the others", async () => {
  const { rows } = await pauseAll({
    list: listOf(row("a", "running", true), row("b", "running", true), row("c", "running", true)),
    stop: async (key) => { if (key === "a") throw new Error("Request failed (502)"); return key === "b" ? { status: "exiting" } : { status: "exiting", note: "the open session is NOT managed here" }; },
  });
  assert.deepEqual(rows.map((r) => r.ok), [false, true, false]);
  assert.match(rows[0].text, /^Pause couldn't be confirmed\. Check Alpaca\. \(Request failed \(502\)\)$/);
  assert.match(rows[1].text, /^Paused\. An order on its way can still fill, and an open trade is still managed\.$/);
  assert.match(rows[2].text, /NOT managed here/);
});

test("with no list, nothing is asked and it says that nothing was paused", async () => {
  for (const list of [async () => { throw new Error("offline"); }, async () => ({}), async () => null]) {
    const out = await pauseAll({ list, stop: () => assert.fail("must not pause blindly") });
    assert.match(out.error, /^Nothing was paused/);
    assert.equal(out.rows, undefined);
  }
});

test("a pause that couldn't be saved is tried again, even when the server's list says off", async () => {
  const asked = [];
  const refuse = async (key) => { asked.push(key); throw Object.assign(new Error("Press Pause again (made up)."), { status: 503, serverSaid: true }); };
  const first = await pauseAll({ list: listOf(row("u", "running", true)), stop: refuse });
  assert.deepEqual([first.rows[0].ok, first.rows[0].text], [false, "Press Pause again (made up)."]);
  const second = await pauseAll({ list: listOf(row("u", "managing_exits", true, { status: "exiting" })), stop: async (key) => { asked.push(key); return { status: "stopped" }; } });
  assert.deepEqual(asked, ["u", "u"]);
  assert.deepEqual([second.rows[0].ok, second.rows[0].text], [true, "Paused."]);
  const third = await pauseAll({ list: listOf(row("u", "paused", false)), stop: refuse });
  assert.equal(third.rows[0].text, "Was already off.");
});
