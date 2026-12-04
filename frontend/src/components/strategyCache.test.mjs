import assert from "node:assert/strict";
import test from "node:test";

import { FRESH_MS, TTL_MS, createCachedResource, legsVersion } from "./strategyCache.js";

// A fetcher whose responses resolve when the test says so.
function controlled() {
  const pending = [];
  const fetcher = () =>
    new Promise((resolve, reject) => {
      pending.push({ resolve, reject });
    });
  return { fetcher, pending, calls: () => pending.length };
}

function clock(start = 1_000_000) {
  let t = start;
  return { now: () => t, advance: (ms) => (t += ms) };
}

const tick = () => new Promise((r) => setImmediate(r));

test("fresh data is reused without a request", async () => {
  const c = clock();
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: c.now });
  const first = cache.load();
  await tick();
  f.pending[0].resolve({ n: 1 });
  assert.deepEqual(await first, { n: 1 });

  c.advance(FRESH_MS - 1);
  assert.equal(cache.isFresh(), true);
  assert.deepEqual(await cache.load(), { n: 1 });
  assert.equal(f.calls(), 1);
});

test("concurrent loads share one request", async () => {
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: clock().now });
  const a = cache.load();
  const b = cache.load();
  await tick();
  assert.equal(f.calls(), 1);
  f.pending[0].resolve({ n: 1 });
  assert.deepEqual(await a, { n: 1 });
  assert.deepEqual(await b, { n: 1 });
});

test("stale data is still shown while a refresh runs, then replaced", async () => {
  const c = clock();
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: c.now });
  const first = cache.load();
  await tick();
  f.pending[0].resolve({ n: 1 });
  await first;

  c.advance(FRESH_MS + 1);
  assert.equal(cache.isFresh(), false);
  assert.deepEqual(cache.peek(), { n: 1 });
  const seen = [];
  cache.subscribe((d) => seen.push(d));
  const next = cache.load();
  await tick();
  assert.equal(f.calls(), 2);
  f.pending[1].resolve({ n: 2 });
  assert.deepEqual(await next, { n: 2 });
  assert.deepEqual(cache.peek(), { n: 2 });
  assert.deepEqual(seen, [{ n: 2 }]);
});

test("data older than the TTL is dropped", async () => {
  const c = clock();
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: c.now });
  const first = cache.load();
  await tick();
  f.pending[0].resolve({ n: 1 });
  await first;
  c.advance(TTL_MS + 1);
  assert.equal(cache.peek(), null);
});

test("invalidate keeps showing data but forces the next load to refetch", async () => {
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: clock().now });
  const first = cache.load();
  await tick();
  f.pending[0].resolve({ n: 1 });
  await first;

  cache.invalidate();
  assert.deepEqual(cache.peek(), { n: 1 });
  assert.equal(cache.isFresh(), false);
  const next = cache.load();
  await tick();
  assert.equal(f.calls(), 2);
  f.pending[1].resolve({ n: 2 });
  assert.deepEqual(await next, { n: 2 });
  assert.equal(cache.isFresh(), true);
});

test("a response that started before a write is not stored", async () => {
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: clock().now });
  const racing = cache.load();
  await tick();
  cache.invalidate(); // a write lands while the read is in flight
  f.pending[0].resolve({ n: "before write" });
  await racing;
  assert.equal(cache.peek(), null);
  assert.equal(cache.isFresh(), false);
});

test("after a write, a new load does not join the older in-flight request", async () => {
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: clock().now });
  cache.load();
  await tick();
  cache.invalidate();
  const fresh = cache.load();
  await tick();
  assert.equal(f.calls(), 2);
  f.pending[1].resolve({ n: "after write" });
  f.pending[0].resolve({ n: "before write" });
  assert.deepEqual(await fresh, { n: "after write" });
  await tick();
  assert.deepEqual(cache.peek(), { n: "after write" });
});

test("a forced load wins over an older request that resolves later", async () => {
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: clock().now });
  const older = cache.load();
  const forced = cache.load({ force: true });
  await tick();
  assert.equal(f.calls(), 2);
  f.pending[1].resolve({ n: "newer" });
  await forced;
  f.pending[0].resolve({ n: "older" });
  await older;
  assert.deepEqual(cache.peek(), { n: "newer" });
});

test("a failed load keeps the last good data and does not cache the error", async () => {
  const c = clock();
  const f = controlled();
  const cache = createCachedResource(f.fetcher, { now: c.now });
  const first = cache.load();
  await tick();
  f.pending[0].resolve({ n: 1 });
  await first;
  c.advance(FRESH_MS + 1);
  const failing = cache.load();
  await tick();
  f.pending[1].reject(new Error("timeout"));
  await assert.rejects(failing, /timeout/);
  assert.deepEqual(cache.peek(), { n: 1 });
  const retry = cache.load();
  await tick();
  assert.equal(f.calls(), 3);
  f.pending[2].resolve({ n: 2 });
  assert.deepEqual(await retry, { n: 2 });
});

test("legs version ignores the first snapshot and dropped polls", () => {
  let s = { last: undefined, version: 0 };
  s = legsVersion(s, undefined); // live snapshot not loaded yet
  assert.equal(s.version, 0);
  s = legsVersion(s, "QQQ1,QQQ2"); // first snapshot: not a change
  assert.equal(s.version, 0);
  s = legsVersion(s, "QQQ1,QQQ2");
  assert.equal(s.version, 0);
  s = legsVersion(s, undefined); // a dropped poll
  assert.equal(s.version, 0);
  s = legsVersion(s, "QQQ1,QQQ2");
  assert.equal(s.version, 0);
  s = legsVersion(s, ""); // legs closed: a real change
  assert.equal(s.version, 1);
  s = legsVersion(s, "QQQ3,QQQ4");
  assert.equal(s.version, 2);
});
