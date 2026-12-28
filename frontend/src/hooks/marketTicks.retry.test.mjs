// The live-price stream while the feed is down: how often this tab really tries.
import assert from "node:assert/strict";
import test from "node:test";

test("one shared, slower retry for the whole tab", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: Date.parse("2026-12-28T15:31:00Z") });
  const page = Object.assign(new EventTarget(), { visibilityState: "visible" });
  const sockets = [];
  let mode = "drops"; // what the server does with a new stream
  class FakeSocket {
    constructor(url) {
      this.symbols = new URL(url).searchParams.get("symbols").split(",");
      this.at = Date.now();
      sockets.push(this);
      queueMicrotask(() => this.answer());
    }
    say(m) { this.onmessage?.({ data: JSON.stringify(m) }); }
    answer() {
      if (mode === "drops") { this.say({ type: "status", connected: true }); this.say({ type: "status", connected: false }); this.onclose?.({ code: 1013 }); }
      if (mode === "works") { this.say({ type: "status", connected: true }); this.say({ type: "ticks", ticks: [{ symbol: this.symbols[0], time: Date.now(), price: 1, size: 1 }] }); }
    }
    close() { this.closed = true; }
  }
  const names = { document: page, WebSocket: FakeSocket, location: new URL("https://example.test/"), requestAnimationFrame: () => 1, cancelAnimationFrame() {} };
  const before = Object.fromEntries(Object.keys(names).map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)]));
  for (const [k, value] of Object.entries(names)) Object.defineProperty(globalThis, k, { value, configurable: true, writable: true });
  const settle = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
  const pass = async (s) => { for (let i = 0; i < s; i++) { t.mock.timers.tick(1000); await settle(); } };
  try {
    const { pricesDownSince, subscribeFeed, subscribeMarketTicks } = await import("./marketTicks.js?retry");
    const said = [];
    subscribeFeed((v) => said.push(v));
    const many = Array.from({ length: 45 }, (_, i) => "S" + i); // three streams
    let stop = subscribeMarketTicks(many, () => {}, () => {});
    await settle();
    assert.equal(sockets.length, 3, "all three at first");
    await pass(600);
    const minute = sockets.filter((s) => s.at > Date.now() - 60_000).length;
    assert.ok(minute <= 2, `${minute} tries in the last minute`);
    assert.ok(sockets.length <= 3 + 6 + 9, `${sockets.length} tries in ten minutes`);
    assert.equal(pricesDownSince(), Date.parse("2026-12-28T15:31:00Z"));

    // Another page with other symbols doesn't start over.
    let n = sockets.length;
    stop();
    stop = subscribeMarketTicks(["QQQ"], () => {}, () => {});
    await settle();
    assert.equal(sockets.length, n);

    // A hidden tab doesn't try at all; coming back tries once, at once.
    page.visibilityState = "hidden";
    await pass(300);
    assert.ok(sockets.length <= n + 1);
    n = sockets.length;
    await pass(300);
    assert.equal(sockets.length, n);
    page.visibilityState = "visible";
    page.dispatchEvent(new Event("visibilitychange"));
    await settle();
    assert.equal(sockets.length, n + 1);

    // Back to normal by itself: the next try works, the notice goes, all streams connect.
    mode = "works";
    stop();
    stop = subscribeMarketTicks(many, () => {}, () => {});
    await pass(61);
    assert.equal(pricesDownSince(), null);
    assert.equal(said.at(-1), null);
    assert.equal(sockets.filter((s) => s.at > Date.now() - 61_000).length, 3);
    // A stream that worked and drops is tried again after a second.
    n = sockets.length;
    sockets.at(-1).onclose({ code: 1006 });
    await pass(1);
    assert.equal(sockets.length, n + 1);
    // Accepted, but never answered: given up after half a minute, and the waits go on.
    mode = "drops";
    for (const x of sockets.filter((x) => !x.closed)) x.onclose?.({ code: 1006 });
    await pass(200);
    assert.notEqual(pricesDownSince(), null);
    mode = "silent";
    await pass(70);
    const silent = sockets.at(-1);
    assert.ok(!silent.closed || sockets.length > n);
    n = sockets.length;
    await pass(200);
    assert.ok(silent.closed, "the silent stream is closed");
    const more = sockets.length - n;
    assert.ok(more >= 1 && more <= 4, `${more} tries in 200 s of silence`);
    mode = "works";
    await pass(95);
    assert.equal(pricesDownSince(), null, "it recovers by itself");
    // A late close of a stream that was given up changes nothing.
    n = sockets.length;
    silent.onclose({ code: 1006 });
    await pass(70);
    assert.equal(sockets.length, n);
    assert.equal(pricesDownSince(), null);
    // A working stream that says "not connected" and stays open is given up too.
    sockets.at(-1).say({ type: "status", connected: false });
    await pass(29);
    assert.equal(sockets.length, n);
    await pass(3);
    assert.equal(sockets.length, n + 1);
    assert.equal(pricesDownSince(), null);
    // Refused for login: no more tries.
    mode = "none";
    n = sockets.length;
    for (const s of sockets.slice(-4)) if (!s.closed) s.onclose?.({ code: 4401 });
    await pass(120);
    assert.equal(sockets.length, n);
    stop();
  } finally {
    for (const [k, d] of Object.entries(before)) if (d) Object.defineProperty(globalThis, k, d); else delete globalThis[k];
  }
});
