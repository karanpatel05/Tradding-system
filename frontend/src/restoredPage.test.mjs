import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { guardRestoredPage } from "./restoredPage.js";

function page() {
  const on = {};
  const log = [];
  const win = {
    addEventListener: (name, fn) => { on[name] = fn; },
    document: { documentElement: { style: {} } },
    location: { reload: () => log.push("reload, page " + (win.document.documentElement.style.visibility || "visible")) },
  };
  guardRestoredPage(win);
  return { on, log, win };
}

test("a page brought back from the browser's cache stays blank and loads again", () => {
  const { on, log } = page();
  on.pageshow({ persisted: false });
  assert.deepEqual(log, [], "a normal load isn't repeated");
  on.pagehide({ persisted: true });
  on.pageshow({ persisted: true });
  assert.deepEqual(log, ["reload, page hidden"]);
});

test("the dashboard's page uses it, and a logout leaves no account page to go back to", () => {
  const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
  assert.match(read("./console.jsx"), /^guardRestoredPage\(\);$/m);
  const gate = read("./components/SessionGate.jsx");
  assert.match(gate, /window\.location\.replace\(HOME\)/);
  assert.doesNotMatch(gate, /location\.(assign|href)/);
});
