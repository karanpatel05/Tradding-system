import assert from "node:assert/strict";
import test from "node:test";

import { closeNotice, dropNotice, pauseAnswer, pauseFailed, pauseStrategy, readNotices, readWaiting, subscribeNotices, withUnsavedPause } from "./pauseNotice.js";

const entry = (order_may_fill, text = "made-up words") => ({ status: "exiting", entry: { order_may_fill, held: null, text } });

test("QQQ's answer: the server's words, standing out unless an order surely can't fill", () => {
  assert.deepEqual(pauseAnswer(entry(false)), { tone: "ok", text: "Paused. made-up words" });
  for (const v of [true, null, undefined]) assert.deepEqual(pauseAnswer(entry(v)), { tone: "warn", text: "Paused. made-up words" });
  for (const empty of ["", null, 5]) assert.deepEqual(pauseAnswer(entry(null, empty)), { tone: "warn", text: "Paused. An entry order may still fill. Check Alpaca." });
});

test("without the field: XSP and an older server, as before", () => {
  assert.deepEqual(pauseAnswer({ status: "stopped" }), { tone: "ok", text: "Paused." });
  assert.match(pauseAnswer({ status: "exiting" }).text, /^Paused\. An order on its way can still fill, and an open trade is still managed\.$/);
  assert.deepEqual(pauseAnswer({ status: "exiting", note: "The session is NOT managed here" }).tone, "warn");
});

test("the answer stays until it is closed; a failure is said and never thrown", async () => {
  let told = 0;
  const off = subscribeNotices(() => { told += 1; });
  await pauseStrategy("qqq", async () => entry(true));
  await pauseStrategy("xsp", async () => { throw new Error("Request failed"); });
  assert.ok(told >= 2, "the page is told of each answer");
  assert.deepEqual(readNotices().xsp, { tone: "error", text: "Pause couldn't be confirmed. Check Alpaca. (Request failed)" });
  assert.equal(readNotices().qqq.tone, "warn");
  closeNotice("xsp");
  assert.deepEqual(Object.keys(readNotices()), ["qqq"]);
  closeNotice("qqq");
  off();
});

test("no answer at all: not confirmed, after 20 seconds, for one strategy and for Pause all", async (t) => {
  const { pauseAll } = await import("./pauseAll.js");
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const never = () => new Promise(() => {});
  const settle = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
  const list = async () => ({ strategies: [{ key: "a", name: "A", ready: true, running: true }, { key: "b", name: "B", ready: true, running: true }] });
  const one = pauseStrategy("qqq", never);
  const all = pauseAll({ list, stop: (key) => (key === "a" ? never() : Promise.resolve({ status: "stopped" })) });
  const noList = pauseAll({ list: never, stop: never });
  await settle();
  t.mock.timers.tick(19_000);
  await settle();
  assert.equal(readNotices().qqq, undefined, "a slow answer still counts");
  t.mock.timers.tick(1_000);
  await one;
  const text = "Pause couldn't be confirmed. Check Alpaca. (no answer after 20 seconds)";
  assert.deepEqual(readNotices().qqq, { tone: "error", text });
  assert.deepEqual((await all).rows.map((r) => [r.ok, r.text]), [[false, text], [true, "Paused."]]);
  assert.match((await noList).error, /^Nothing was paused: .*no answer after 20 seconds/);
  closeNotice("qqq");
});

test("a pause that couldn't be saved: the server's words as they are, and never shown as off", async () => {
  const { switchModel } = await import("./strategySwitch.js");
  const said = "New orders are held, but the pause could not be saved: don't restart the app, and press Pause again.";
  const refuse = (status, message) => async () => { throw Object.assign(new Error(message), { status, serverSaid: Boolean(status) }); };
  const off = { key: "qqq", name: "QQQ", ready: true, running: false, controls: { state: "paused", label: "Paused", running: false, can_start: true, can_pause: false } };
  await pauseStrategy("qqq", refuse(503, said));
  assert.equal(readNotices().qqq.text, said);
  for (const step of ["open", "closed"]) {
    const m = switchModel(withUnsavedPause(off, readNotices()), "live");
    assert.deepEqual([m.on, m.enabled, m.confirm.label], [true, true, "Pause"], step);
    closeNotice("qqq");
  }
  assert.equal(readNotices().qqq.closed, true);
  await pauseStrategy("qqq", refuse(undefined, "Failed to fetch"));
  assert.match(readNotices().qqq.text, /^Pause couldn't be confirmed/);
  assert.equal(withUnsavedPause(off, readNotices()).running, true, "still not saved after another failure");
  // The controls say "paused" although nothing was saved; only the saved status settles it.
  for (const status of ["scanning", "active", "idle", undefined]) assert.equal(withUnsavedPause({ ...off, status }, readNotices()).running, true, String(status));
  for (const status of ["stopped", "exiting"]) assert.equal(withUnsavedPause({ ...off, status }, readNotices()).running, false, status);
  await pauseStrategy("qqq", async () => ({ status: "stopped" }));
  assert.equal(withUnsavedPause(off, readNotices()), off, "saved now: the server's own state again");
  dropNotice("qqq");
  // Any other failure, a bare 503 included, keeps the general words.
  for (const e of [[503, "Service Unavailable"], [500, "It broke."], [undefined, "Failed to fetch"]]) {
    const n = pauseFailed(Object.assign(new Error(e[1]), { status: e[0], serverSaid: e[0] === 500 }));
    assert.match(n.text, /^Pause couldn't be confirmed\. Check Alpaca\./);
    assert.equal(n.again, undefined);
  }
});

test("a pause that never answers locks only its own strategy, and isn't sent twice", async () => {
  const asked = [];
  let answer;
  const stop = (key) => { asked.push(key); return key === "slow" ? new Promise((r) => { answer = r; }) : Promise.resolve({ status: "stopped" }); };
  const first = pauseStrategy("slow", stop);
  const again = pauseStrategy("slow", stop); // from its Details page
  assert.deepEqual(readWaiting(), { slow: true });
  assert.equal((await pauseStrategy("other", stop)).text, "Paused.");
  assert.deepEqual(readWaiting(), { slow: true }, "still waiting, and only that one");
  assert.deepEqual(asked, ["slow", "other"]);
  answer({ status: "stopped" });
  assert.equal(await first, await again);
  assert.deepEqual(readWaiting(), {});
  dropNotice("slow");
  dropNotice("other");
});
