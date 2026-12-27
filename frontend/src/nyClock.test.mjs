import assert from "node:assert/strict";
import test from "node:test";
import { execFileSync } from "node:child_process";
import { newYorkTime, placeOnLine } from "./nyClock.js";

test("New York time in winter, summer and at midnight and noon", () => {
  assert.deepEqual(newYorkTime(new Date("2026-01-15T15:42:00Z")), { time: "10:42", period: "am", minutes: 642 });
  assert.deepEqual(newYorkTime(new Date("2026-07-15T14:42:00Z")), { time: "10:42", period: "am", minutes: 642 });
  assert.deepEqual(newYorkTime(new Date("2026-01-15T05:05:00Z")), { time: "12:05", period: "am", minutes: 5 });
  assert.deepEqual(newYorkTime(new Date("2026-01-15T17:05:00Z")), { time: "12:05", period: "pm", minutes: 725 });
});

test("the browser's own time zone makes no difference", () => {
  const code = `import("${new URL("./nyClock.js", import.meta.url)}").then((m) => console.log(m.newYorkTime(new Date("2026-01-15T15:42:00Z")).time))`;
  for (const TZ of ["Asia/Tokyo", "America/Los_Angeles", "UTC"]) {
    assert.equal(execFileSync(process.execPath, ["-e", code], { env: { ...process.env, TZ }, encoding: "utf8" }).trim(), "10:42", TZ);
  }
});

test("the line runs forward all day and stays on the screen", () => {
  let last = -1;
  for (let m = 0; m < 1440; m += 1) {
    const x = placeOnLine(m);
    assert.ok(x > last && x >= 0 && x <= 100, String(m));
    last = x;
  }
});
