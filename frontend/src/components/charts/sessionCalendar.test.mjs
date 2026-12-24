import assert from "node:assert/strict";
import test from "node:test";

import { __resetSessionCalendar, nextSessionClose } from "./sessionCalendar.js";

const settle = () => new Promise((r) => setTimeout(r, 0));

test("a failing market status is asked at most once per 15 s, however often the close is read", async () => {
  __resetSessionCalendar();
  const realFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new TypeError("network down"); };
  try {
    const T = Date.UTC(2026, 11, 24, 15);
    for (let i = 0; i < 200; i++) {            // e.g. every alert poll and countdown render
      assert.equal(nextSessionClose(T + i * 5), null);
      await settle();                            // let each failed request finish
    }
    assert.equal(calls, 1, "one request in the first 15 s");
    nextSessionClose(T + 14_000); await settle();
    assert.equal(calls, 1, "still one just before 15 s");
    nextSessionClose(T + 15_001); await settle();
    assert.equal(calls, 2, "a second one after 15 s");
  } finally {
    globalThis.fetch = realFetch;
    __resetSessionCalendar();
  }
});
