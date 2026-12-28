import assert from "node:assert/strict";
import test from "node:test";
import { createFeedRetry } from "./feedRetry.js";

test("the waits grow to a minute, streams that drop together count once, and only prices reset them", () => {
  let t = 1_000_000;
  const feed = createFeedRetry(() => t);
  assert.equal(feed.waitMs(), 0);
  const waits = [];
  for (let i = 0; i < 9; i++) {
    feed.failed();
    feed.failed(); // a second stream, at the same moment
    waits.push(feed.waitMs() / 1000);
    t += feed.waitMs();
  }
  assert.deepEqual(waits, [1, 2, 5, 10, 20, 30, 60, 60, 60]);
  assert.equal(feed.downSince(), 1_000_000);
  feed.worked();
  assert.deepEqual([feed.waitMs(), feed.failing(), feed.downSince()], [0, false, null]);
  feed.failed();
  assert.equal(feed.waitMs(), 1000);
  assert.equal(feed.downSince(), null, "one short drop is no notice");
});

test("the notice: since when, in New York time, and only about prices", async () => {
  const { createServer } = await import("vite");
  const vite = await createServer({ root: new URL("../..", import.meta.url).pathname, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true, include: [] } });
  try {
    const { default: Banner, downText } = await vite.ssrLoadModule("/src/components/PriceFeedBanner.jsx");
    assert.equal(downText(Date.parse("2026-12-28T15:31:00Z")), "Live prices are down since 10:31 ET. The app keeps trying.");
    const { createElement } = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    assert.equal(renderToString(createElement(Banner)), "", "nothing while prices come");
  } finally {
    await vite.close();
  }
});
