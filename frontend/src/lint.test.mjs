// No undefined names anywhere in src (eslint no-undef, eslint.config.js). Runs in the
// existing CI step (node --test 'src/**/*.test.mjs'), so ci.yml needn't change. Catches
// what the smoke render can't reach: nested components and branches that didn't render.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { ESLint } from "eslint";

const cwd = fileURLToPath(new URL("..", import.meta.url));

test("no undefined names or conditional hooks in src (eslint)", async () => {
  const eslint = new ESLint({ cwd });
  const results = await eslint.lintFiles(["src"]);
  const errors = results.flatMap((r) =>
    r.messages.filter((m) => m.severity === 2).map((m) => `${r.filePath.slice(cwd.length)}:${m.line}:${m.column} ${m.message}`),
  );
  assert.deepEqual(errors, [], `undefined names:\n${errors.join("\n")}`);
});
