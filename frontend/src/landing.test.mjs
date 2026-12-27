// The front page inside the app: which address opens what, what the page holds, and that
// it can't pull in the login or the dashboard.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { appPage } from "../../site/content.mjs";
import { firstLoad } from "./firstLoad.mjs";
import { DASHBOARD, routeFor } from "./route.js";
// The public page's own tests, so they run wherever these do.
import "../../site/site.test.mjs";

const source = readFileSync(new URL("../../site/src/index.html", import.meta.url), "utf8");

test("the main address is the landing page, and everything else the dashboard", () => {
  assert.deepEqual(routeFor({ pathname: "/" }), { page: "landing" });
  assert.deepEqual(routeFor({ pathname: "/", search: "?utm=x" }), { page: "landing" });
  for (const pathname of ["/dashboard", "/dashboard/", "/strategies"]) assert.deepEqual(routeFor({ pathname, search: "?strategy=xsp_iron_fly" }), { page: "dashboard" });
});

test("a link from before the split still opens its strategy", () => {
  assert.deepEqual(routeFor({ pathname: "/", search: "?strategy=xsp_iron_fly" }), { page: "dashboard", moveTo: "/dashboard?strategy=xsp_iron_fly" });
  assert.equal(routeFor({ pathname: "/", search: "?strategy=x", hash: "#y" }).moveTo, "/dashboard?strategy=x#y");
  assert.equal(routeFor({ pathname: "/", search: "?backtest=qqq_credit_spread" }).moveTo, "/dashboard?backtest=qqq_credit_spread");
});

test("after a logout, Back can't show the account again", () => {
  const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
  const gate = read("./components/SessionGate.jsx");
  assert.match(gate, /window\.location\.replace\(HOME\)/);
  assert.doesNotMatch(gate, /location\.(assign|href)/);
  assert.match(read("./console.jsx"), /addEventListener\("pageshow", \(e\) => \{\s*if \(e\.persisted\) window\.location\.reload\(\);/);
});

test("other sites never get the app's address, and its own requests keep theirs", () => {
  assert.match(readFileSync(new URL("../index.html", import.meta.url), "utf8"), /<meta name="referrer" content="same-origin" \/>/);
});

test("the app's copy is the public page, with a direct Log in and no saved address", () => {
  const page = appPage(source, DASHBOARD);
  assert.match(page, /<a class="btn sec" id="login" href="\/dashboard">Log in<\/a>/);
  assert.doesNotMatch(page, /<dialog|id="forget"|This is my dashboard|{{|<script|public copy only/);
  for (const text of ["Automated trading that checks first", "Sample data", "Karan Patel", "It trades real money", "Not investment advice"]) assert.ok(page.includes(text), text);
});

test("the landing page downloads nothing of the login or the dashboard", () => {
  const files = firstLoad("src/main.js", "src/landing.js");
  assert.ok(files.includes("src/session.js"), "the walk works");
  assert.deepEqual(files.filter((f) => /components\/|console\.jsx|Operator|App\.jsx|src\/api\.js|operator\.css/.test(f)), []);
});

test("its one request is the session check", () => {
  const code = readFileSync(new URL("./landing.js", import.meta.url), "utf8");
  assert.deepEqual([...code.matchAll(/\/api\/[\w/]+/g)].map((m) => m[0]), ["/api/session"]);
});

test("a phone's home-screen shortcut opens the dashboard, and stays the same app", () => {
  const manifest = JSON.parse(readFileSync(new URL("../public/manifest.json", import.meta.url), "utf8"));
  assert.equal(manifest.start_url, DASHBOARD);
  assert.equal(manifest.id, "/");
});
