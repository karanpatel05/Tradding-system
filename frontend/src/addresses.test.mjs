// The app is one page: "/" and "/dashboard" both open the dashboard, or the login first.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(join(root, p), "utf8");
const sources = readdirSync(join(root, "src"), { recursive: true })
  .map(String).filter((f) => /\.jsx?$/.test(f) && !f.startsWith("redesign"));

test("every address opens the same page: nothing chooses by the path", () => {
  assert.match(read("index.html"), /<script type="module" src="\/src\/main\.jsx"><\/script>/);
  for (const f of sources) assert.doesNotMatch(read("src/" + f), /location\.pathname|\{ pathname/, f);
});

test("a link to one strategy is read from the address, at any path", () => {
  assert.match(read("src/App.jsx"), /new URLSearchParams\(window\.location\.search\)/);
});

test("a home-screen shortcut opens the dashboard, and stays the same app", () => {
  const manifest = JSON.parse(read("public/manifest.json"));
  assert.equal(manifest.start_url, "/dashboard");
  assert.equal(manifest.id, "/");
});

test("other sites never get the app's address, and its own requests keep theirs", () => {
  assert.match(read("index.html"), /<meta name="referrer" content="same-origin" \/>/);
});

test("the app doesn't need the landing page", () => {
  for (const f of ["index.html", "vite.config.js", ...sources.map((s) => "src/" + s)]) {
    assert.doesNotMatch(read(f), /Landing PAGE|\.\.\/site\//, f);
  }
  assert.doesNotMatch(readFileSync(join(root, "../backend/Dockerfile"), "utf8"), /Landing PAGE/);
});
