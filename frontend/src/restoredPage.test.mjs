import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { guardRestoredPage } from "./restoredPage.js";

// A stand-in window. `reloads` holds what was on screen at each reload.
function page() {
  const on = {};
  const reloads = [];
  const add = (name, fn) => { on[name] = fn; };
  const style = {};
  const win = {
    now: 0,
    addEventListener: add,
    performance: { now: () => win.now },
    document: { documentElement: { style }, visibilityState: "visible", addEventListener: add },
    location: { reload: () => reloads.push(style.visibility || "visible") },
  };
  guardRestoredPage(win);
  const fire = {
    leave: () => on.pagehide({}),
    show: (persisted) => on.pageshow({ persisted }),
    focus: () => on.focus(),
    see: (visibilityState) => { win.document.visibilityState = visibilityState; on.visibilitychange(); },
  };
  return { fire, reloads, win, look: () => style.visibility || "visible" };
}

test("a first load isn't repeated", () => {
  const { fire, reloads, look } = page();
  fire.show(false);
  assert.deepEqual(reloads, []);
  assert.equal(look(), "visible");
});

test("restored from the cache: blank until one reload, whichever event comes first", () => {
  for (const order of [["see", "show"], ["show", "see"]]) {
    const { fire, reloads, look } = page();
    fire.leave();
    fire.see("hidden");
    for (const step of order) {
      if (step === "see") fire.see("visible");
      else fire.show(true);
      assert.equal(look(), "hidden", `${order}: after ${step}`);
    }
    assert.deepEqual(reloads, ["hidden"], String(order));
  }
});

test("kept alive after being left: any way back into view reloads it", () => {
  for (const back of [(f) => f.see("visible"), (f) => f.show(false), (f) => f.focus()]) {
    const { fire, reloads, look } = page();
    fire.leave();
    fire.see("hidden");
    assert.deepEqual(reloads, [], "not while it is out of sight");
    back(fire);
    assert.deepEqual(reloads, ["hidden"]);
    assert.equal(look(), "hidden");
  }
});

test("switching apps or tabs neither blanks nor reloads", () => {
  const { fire, reloads, look } = page();
  for (const state of ["hidden", "visible", "hidden", "visible"]) {
    fire.see(state);
    fire.focus();
  }
  assert.deepEqual(reloads, []);
  assert.equal(look(), "visible");
});

test("no reload loop, but a reload that was stopped can be tried again", () => {
  const { fire, reloads, win } = page();
  fire.leave();
  for (let i = 0; i < 5; i += 1) fire.see("visible");
  assert.equal(reloads.length, 1);
  win.now = 6000;
  assert.equal(reloads.length, 1, "time alone doesn't reload");
  fire.see("visible");
  assert.deepEqual(reloads, ["hidden", "hidden"]);
});

test("the dashboard's page uses it, and a logout leaves no account page to go back to", () => {
  const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
  assert.match(read("./console.jsx"), /^guardRestoredPage\(\);$/m);
  const gate = read("./components/SessionGate.jsx");
  assert.match(gate, /window\.location\.replace\(HOME\)/);
  assert.doesNotMatch(gate, /location\.(assign|href)/);
});
