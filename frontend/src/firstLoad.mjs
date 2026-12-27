// For tests: every file these entry files reach through plain imports, relative to
// frontend/. A dynamic import("…") is left out, because it downloads later.
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));

export function firstLoad(...entries) {
  const seen = new Set();
  const walk = (file) => {
    if (seen.has(file)) return;
    seen.add(file);
    if (!/\.m?jsx?$/.test(file)) return;
    for (const [, path] of readFileSync(file, "utf8").matchAll(/^(?:import|export)\s+(?:[\w$*{},\s]+?\s+from\s+)?["'](\.[^"']+)["']/gm)) {
      const next = resolve(dirname(file), path.replace(/\?raw$/, ""));
      assert.ok(existsSync(next), next);
      walk(next);
    }
  };
  entries.forEach((e) => walk(resolve(root, e)));
  return [...seen].map((f) => relative(root, f));
}
