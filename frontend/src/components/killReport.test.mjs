import assert from "node:assert/strict";
import test from "node:test";

import { flattenText, killSummary } from "./killReport.js";

const FLAT = "✓ Zero exposure — fully flat.";

test("fully flat only with fully_flat === true and nothing in the follow-up", () => {
  const ok = killSummary({ fully_flat: true, followup: [] });
  assert.equal(ok.tone, "ok");
  assert.equal(ok.headline, FLAT);
  assert.equal(ok.note, null);
  assert.equal(killSummary({ fully_flat: true }).headline, FLAT); // older server
  assert.equal(killSummary({ fully_flat: "yes", followup: [] }).tone, "warn");
});

test("every warn headline avoids 'fully flat', and the exact texts are pinned", () => {
  const cases = [
    [{ fully_flat: true, followup: ["qqq_credit_spread: close order 123 still working"] }, "⚠ After the kill, still being checked:"],
    [{ fully_flat: false, followup: ["kill_followup: the follow-up could not run"] }, "⚠ Not flat. After the kill, still being checked:"],
    [{ fully_flat: false, followup: [] }, "⚠ Partial: exposure remains."],
    [{ fully_flat: false }, "⚠ Partial: exposure remains."],
    [{ fully_flat: true, followup: "oops" }, "⚠ After the kill, still being checked:"],
  ];
  for (const [report, headline] of cases) {
    const out = killSummary(report);
    assert.equal(out.tone, "warn");
    assert.equal(out.headline, headline);
    assert.doesNotMatch(out.headline, /fully flat/i);
  }
});

test("the error headline keeps its reason", () => {
  const out = killSummary({ error: "Request failed (502)" });
  assert.equal(out.tone, "error");
  assert.equal(out.headline, "Kill failed: Request failed (502)");
  assert.equal(killSummary(null), null);
});

test("lines: shown as-is, blanks dropped, several kept in order, odd formats warn", () => {
  const two = killSummary({ fully_flat: true, followup: ["a: one", "", "b: two"] });
  assert.deepEqual(two.lines.map((l) => l.text), ["a: one", "b: two"]);
  const blank = killSummary({ fully_flat: true, followup: [""] });
  assert.equal(blank.tone, "ok"); // an empty line carries nothing
  assert.deepEqual(blank.lines, []);
  const odd = killSummary({ fully_flat: true, followup: { x: 1 } });
  assert.equal(odd.tone, "warn");
  assert.match(odd.lines[0].text, /unexpected format/);
  assert.equal(killSummary({ fully_flat: true, followup: [42] }).lines[0].text, "42");
});

test("'alerted' comes only from followup_alerted, never from the wording", () => {
  const lines = ["q: QQQ 670 call still holds 61", "q: close order 9 still working"];
  const none = killSummary({ fully_flat: false, followup: lines });
  assert.deepEqual(none.lines.map((l) => l.alerted), [false, false]);
  const marked = killSummary({ fully_flat: false, followup: lines, followup_alerted: [false, true] });
  assert.deepEqual(marked.lines.map((l) => l.alerted), [false, true]);
  const mismatched = killSummary({ fully_flat: false, followup: lines, followup_alerted: [true] });
  assert.deepEqual(mismatched.lines.map((l) => l.alerted), [false, false]);
  const truthy = killSummary({ fully_flat: false, followup: lines, followup_alerted: [1, "yes"] });
  assert.deepEqual(truthy.lines.map((l) => l.alerted), [false, false]);
});

test("the note says 're-checks' only when the server says a re-check is scheduled", () => {
  const lines = ["q: still working"];
  assert.doesNotMatch(killSummary({ fully_flat: true, followup: lines }).note, /re-checks/);
  assert.match(killSummary({ fully_flat: true, followup: lines, followup_recheck: true }).note, /re-checks about a minute later/);
});

test("flatten text shows the error when the flatten failed", () => {
  assert.equal(flattenText({ attempted: true, ok: false, error: "SPY held", detail: "No open positions" }), "SPY held");
  assert.equal(flattenText({ attempted: true, ok: true, detail: "Closed 4 legs" }), "Closed 4 legs");
  assert.equal(flattenText({ attempted: true, error: "x" }), "x");
  assert.equal(flattenText({ attempted: false, detail: "n/a" }), null);
  assert.equal(flattenText(null), null);
});

test("a backend that can't send: says nothing was sent, never flat or partial", () => {
  const why = "this process can't send orders: it was not started as the live service";
  const headline = `⚠ Nothing was sent to Alpaca: ${why}. Positions may still be open. Check them at Alpaca directly.`;
  // Whatever fully_flat and the follow-up say, including the "not attempted" true.
  for (const fully_flat of [true, false, undefined]) {
    for (const followup of [undefined, [], ["qqq_credit_spread: close order 123 still working"]]) {
      const out = killSummary({ fully_flat, followup, nothing_sent: why, followup_recheck: true });
      assert.equal(out.headline, headline);
      assert.equal(out.tone, "error");
      assert.equal(out.note, null);
      assert.equal(out.lines.length, followup?.length ?? 0);
      assert.doesNotMatch(out.headline, /flat|partial/i);
    }
  }
  assert.equal(killSummary({ nothing_sent: why + "." }).headline, headline);
  assert.equal(killSummary({ nothing_sent: true }).headline, "⚠ Nothing was sent to Alpaca. Positions may still be open. Check them at Alpaca directly.");
  // Absent, null or empty: the normal report.
  for (const nothing_sent of [undefined, null, "", false]) assert.equal(killSummary({ fully_flat: true, nothing_sent }).headline, FLAT);
});
