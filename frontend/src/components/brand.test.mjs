import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import test from "node:test";

import { BRAND_NAME, LOGO_VIEWBOX, MARK_PATH, WORDMARK_PATH } from "./brand.js";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
const html = read("../../index.html");

test("the name is spelled exactly, in the tab title and the manifest", () => {
  assert.equal(BRAND_NAME, "KESHA Capitals");
  assert.match(html, /<title>KESHA Capitals<\/title>/);
  const m = JSON.parse(read("../../public/manifest.json"));
  assert.equal(m.name, BRAND_NAME);
  assert.equal(m.short_name, BRAND_NAME);
});

test("the app's logo is the same drawing as the saved SVGs", () => {
  for (const on of ["dark", "light"]) {
    const svg = read(`../../../docs/brand/logo-line-on-${on}.svg`);
    assert.ok(svg.includes(`viewBox="${LOGO_VIEWBOX}"`) && svg.includes(MARK_PATH) && svg.includes(WORDMARK_PATH), on);
    assert.doesNotMatch(svg, /<text|font-family/, "outlines, no font needed");
  }
});

test("every icon the page and the manifest name exists", () => {
  const m = JSON.parse(read("../../public/manifest.json"));
  const files = [...html.matchAll(/<link rel="(?:icon|apple-touch-icon|manifest)"[^>]*href="([^"]+)"/g)].map((x) => x[1]);
  assert.equal(files.length, 5);
  for (const f of [...files, ...m.icons.map((i) => i.src)]) assert.ok(existsSync(new URL(`../../public${f}`, import.meta.url)), f);
});
