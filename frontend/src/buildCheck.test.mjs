import assert from "node:assert/strict";
import test from "node:test";

import { currentEntry, entryFromHtml, isStale } from "./buildCheck.js";

const built = (hash) =>
  `<!doctype html><html><head><script type="module" crossorigin src="/assets/index-${hash}.js"></script>` +
  `<link rel="stylesheet" crossorigin href="/assets/index-${hash}.css"></head><body><div id="root"></div></body></html>`;

test("reads the hashed entry bundle from a built index.html", () => {
  assert.equal(entryFromHtml(built("Abc123")), "/assets/index-Abc123.js");
  assert.equal(entryFromHtml(`<script src="/assets/x.js" type="module"></script>`), "/assets/x.js");
  assert.equal(entryFromHtml(`<script type="module" src="/src/main.jsx"></script>`), null); // dev server
  assert.equal(entryFromHtml("<h1>Login required</h1>"), null);
  assert.equal(entryFromHtml(null), null);
});

test("stale only when both builds are known and differ", () => {
  assert.equal(isStale("/assets/index-a.js", "/assets/index-b.js"), true);
  assert.equal(isStale("/assets/index-a.js", "/assets/index-a.js"), false);
  assert.equal(isStale(null, "/assets/index-b.js"), false);
  assert.equal(isStale("/assets/index-a.js", null), false);
});

test("current entry comes from this page's module script", () => {
  const doc = (src) => ({ querySelector: () => (src ? { getAttribute: () => src } : null) });
  assert.equal(currentEntry(doc("/assets/index-a.js")), "/assets/index-a.js");
  assert.equal(currentEntry(doc(null)), null);
  assert.equal(currentEntry(undefined), null);
});
