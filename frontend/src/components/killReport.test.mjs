import assert from "node:assert/strict";
import test from "node:test";

import { killSummary } from "./killReport.js";

test("fully flat only with zero exposure and an empty follow-up", () => {
  const ok = killSummary({ fully_flat: true, followup: [] });
  assert.equal(ok.tone, "ok");
  assert.match(ok.headline, /fully flat/);
  assert.equal(ok.note, null);
});

test("a follow-up line overrides fully_flat: warning, lines shown, never 'fully flat'", () => {
  const out = killSummary({ fully_flat: true, followup: ["qqq_credit_spread: close order 123 still working"] });
  assert.equal(out.tone, "warn");
  assert.doesNotMatch(out.headline, /fully flat/);
  assert.equal(out.headline, "⚠ After the kill, still being checked:");
  assert.deepEqual(out.lines, [{ text: "qqq_credit_spread: close order 123 still working", alerted: true }]);
  assert.match(out.note, /still filling/);
  assert.match(out.note, /about a minute later/);
  const notFlat = killSummary({ fully_flat: false, followup: ["kill_followup: the follow-up could not run"] });
  assert.equal(notFlat.tone, "warn");
  assert.match(notFlat.headline, /Not fully flat\. After the kill, still being checked:/);
});

test("not flat without follow-up, older servers, errors", () => {
  assert.equal(killSummary({ fully_flat: false, followup: [] }).tone, "warn");
  const old = killSummary({ fully_flat: true });
  assert.equal(old.tone, "ok");
  assert.equal(old.note, null);
  assert.equal(killSummary({ fully_flat: false }).tone, "warn");
  assert.equal(killSummary({ error: "Request failed" }).tone, "error");
  assert.equal(killSummary(null), null);
  // Anything other than literal true is not flat.
  assert.equal(killSummary({ fully_flat: "yes", followup: [] }).tone, "warn");
});

test("'still holds' lines are re-checked, not alerted; every other line is marked alerted", () => {
  const out = killSummary({ fully_flat: false, followup: [
    "qqq_credit_spread: QQQ 670 call still holds 61",
    "qqq_credit_spread: the check is still running after 20 s",
    "kill_followup: the follow-up could not run",
  ] });
  assert.deepEqual(out.lines.map((l) => l.alerted), [false, true, true]);
  assert.equal(out.lines[1].text, "qqq_credit_spread: the check is still running after 20 s");
});
