import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";

test("an error knows whether its words are the app server's own", async () => {
  const vite = await createServer({ root: new URL("..", import.meta.url).pathname, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true, include: [] } });
  const real = globalThis.fetch;
  try {
    const { api } = await vite.ssrLoadModule("/src/api.js");
    const ask = async (body, status) => {
      globalThis.fetch = async () => new Response(body, { status, statusText: "Service Unavailable" });
      return api.stop("qqq").then(() => assert.fail("must throw"), (e) => [e.status, e.serverSaid, e.message]);
    };
    assert.deepEqual(await ask('{"detail":"Press Pause again (made up)"}', 503), [503, true, "Press Pause again (made up)"]);
    assert.deepEqual(await ask("<html>busy</html>", 503), [503, false, "Service Unavailable"]);
    assert.deepEqual((await ask('{"detail":""}', 503)).slice(0, 2), [503, false]);
  } finally {
    globalThis.fetch = real;
    await vite.close();
  }
});
