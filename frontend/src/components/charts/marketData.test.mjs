import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import { api } from "../../api.js";
import { subscribeBars } from "./marketData.js";

const start = Date.UTC(2026, 10, 27, 14, 30);
const bar = (minutes, price, volume = 100) => ({ time: start + minutes * 60000,
  open: price, high: price, low: price, close: price, volume });

function setup(t, symbol, interval) {
  const requests = [];
  const states = [];
  let socket;
  class TestSocket {
    constructor() { socket = this; }
    send(message) { this.onmessage({ data: JSON.stringify(message) }); }
    close() {}
  }
  const globals = {
    location: new URL("http://localhost/"),
    WebSocket: TestSocket,
    requestAnimationFrame: fn => setTimeout(fn, 0),
    cancelAnimationFrame: clearTimeout,
  };
  for (const [key, value] of Object.entries(globals)) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => descriptor ? Object.defineProperty(globalThis, key, descriptor) : delete globalThis[key]);
  }
  for (const method of ["marketBars", "marketBarsPreview"]) {
    t.mock.method(api, method, (...args) => new Promise((resolve, reject) => {
      requests.push({ method, args, resolve, reject });
    }));
  }
  const startChart = (publish = state => states.push(state)) => subscribeBars(symbol, interval, publish, () => false);
  const stop = startChart();
  t.after(stop);
  return {
    states, requests, startChart, latest: () => states.at(-1),
    preview: requests.find(r => r.method === "marketBarsPreview"),
    full: requests.find(r => r.method === "marketBars"),
    status: connected => socket.send({ type: "status", connected }),
    tick: (minutes, price, updatesPrice = true) => {
      socket.send({ type: "ticks", ticks: [{ symbol, time: start + minutes * 60000 + 1000,
        price, size: 3, updatesPrice }] });
      // A status event flushes all trades already received in this browser frame.
      socket.send({ type: "status", connected: true });
    },
  };
}

test("saved candles paint first at the requested interval; the full feed replaces them and retains the latest trade", async t => {
  const chart = setup(t, "TESTFIRST", "1h");
  const copy = [];
  const stopCopy = chart.startChart(state => copy.push(state));
  t.after(stopCopy);
  assert.deepEqual(chart.requests.map(r => r.args), [["TESTFIRST", "1h"], ["TESTFIRST", "15m", false]]);
  await setImmediate();
  chart.status(true);
  chart.preview.resolve({ bars: [bar(0, 100), bar(60, 102)] });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [100, 102]);
  assert.equal(chart.latest().archived, true);
  assert.equal(chart.latest().stale, true);
  assert.deepEqual(copy.at(-1), chart.latest());

  chart.tick(65, 108);
  assert.equal(chart.latest().streaming, true);
  assert.equal(chart.latest().archived, false);
  chart.full.resolve({ source: "tastytrade", bars: [bar(0, 97), bar(15, 99), bar(60, 103)] });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [99, 108]);
  assert.equal(chart.latest().bars.at(-1).volume, 103);
  assert.equal(chart.latest().streaming, true);
  assert.deepEqual(copy.at(-1), chart.latest());
});

test("full history wins when the archive arrives later, including an empty reconnect", async t => {
  const chart = setup(t, "TESTFULL", "5m");
  chart.full.resolve({ source: "tastytrade", bars: [bar(0, 99), bar(5, 101)] });
  await setImmediate();
  chart.status(true);
  chart.preview.resolve({ source: "archive", bars: [bar(0, 70)] });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [99, 101]);
  assert.equal(chart.latest().archived, false);
  chart.status(false);
  chart.status(true);
  const recovery = chart.requests.at(-1);
  assert.deepEqual(recovery.args, ["TESTFULL", "5m", true]);
  recovery.resolve({ bars: [], note: "Feed unavailable" });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [99, 101]);
  assert.equal(chart.latest().stale, true);
  assert.equal(chart.latest().archived, false);
});

test("tick-first startup gains saved history and keeps the trade and source across a feed failure", async t => {
  const chart = setup(t, "TESTTICK", "1m");
  await setImmediate();
  chart.status(true);
  chart.tick(2, 125);
  chart.preview.resolve({ bars: [bar(0, 115), bar(1, 119)] });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [115, 119, 125]);
  chart.full.reject(new Error("Feed unavailable"));
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [115, 119, 125]);
  assert.equal(chart.latest().streaming, true);
  assert.equal(chart.latest().archived, false);
  assert.equal(chart.latest().stale, false);
});

test("an empty feed waits for the archive; late and volume-only prints retain the saved price label", async t => {
  const chart = setup(t, "TESTEMPTY", "1m");
  chart.full.resolve({ bars: [] });
  await setImmediate();
  assert.equal(chart.states.length, 0);
  chart.preview.resolve({ bars: [bar(0, 101), bar(1, 104)] });
  await setImmediate();
  chart.status(true);
  chart.tick(0, 103);
  chart.tick(1, 200, false);
  assert.equal(chart.latest().bars.at(-1).close, 104);
  assert.equal(chart.latest().archived, true);
  assert.equal(chart.latest().streaming, false);
});

test("a recovery queued during startup preserves a successful original snapshot and saved fallback provenance", async t => {
  const chart = setup(t, "TESTRECOVER", "1m");
  await setImmediate();
  chart.status(true);
  chart.status(false);
  chart.status(true);
  chart.full.resolve({ source: "archive", bars: [bar(0, 101), bar(1, 120)] });
  await setImmediate();
  assert.equal(chart.latest().archived, true);
  const recovery = chart.requests.at(-1);
  assert.deepEqual(recovery.args, ["TESTRECOVER", "1m", true]);
  recovery.reject(new Error("Feed unavailable"));
  chart.preview.resolve({ bars: [bar(1, 115)] });
  await setImmediate();
  assert.deepEqual(chart.latest().bars.map(b => b.close), [101, 120]);
  assert.equal(chart.latest().archived, true);
  assert.equal(chart.latest().stale, true);
});
