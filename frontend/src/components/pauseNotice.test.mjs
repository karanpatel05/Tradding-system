import assert from "node:assert/strict";
import test from "node:test";

import { closeNotice, pauseAnswer, pauseStrategy, readNotices, subscribeNotices } from "./pauseNotice.js";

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
  assert.equal(told, 2);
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
