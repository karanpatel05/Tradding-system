// The error boundary keeps Emergency stop on screen when something else breaks. The server
// renderer can't recover from a throw, so the caught state is set by hand here; the real
// crash was tried in a browser.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { firstLoad } from "../firstLoad.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const app = readFileSync(new URL("../App.jsx", import.meta.url), "utf8");

test("each part of the app is contained, and Kill is outside the tabs", () => {
  const tabs = app.slice(app.indexOf("<TabBoundary"), app.indexOf("</TabBoundary>"));
  assert.match(tabs, /^<TabBoundary key=\{tab\}/, "another tab starts clean");
  for (const name of ["ChartWorkspace", "Dashboard", "PositionsTab", "StrategiesTab", "AllocationTab", "BacktestsTab", "CalendarTab", "ApiTab"]) {
    assert.equal(app.split(`<${name}`).length - 1, 1, name);
    assert.ok(tabs.includes(`<${name}`), `${name} is inside the tab boundary`);
  }
  assert.ok(!tabs.includes("KillSwitch"));
  assert.match(app, /<KillBoundary><KillSwitch \/><\/KillBoundary>/);
  assert.match(app, /return <AppBoundary><Shell \/><\/AppBoundary>;/);
  // Everything else drawn beside Kill.
  for (const name of ["ModeBadge", "ConnectionBanner", "StrategyNotices", "SystemDot", "ChartFullscreen"]) {
    for (const [, before] of app.matchAll(new RegExp(`(.{0,60})<${name}[ /]`, "g"))) assert.match(before, /<PartBoundary name="[^"]+">$/, name);
  }
});

test("the bars outside the dashboard can't blank it, or bring it in before login", () => {
  const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
  assert.match(read("../main.jsx"), /<Contain name="[^"]+"><StaleBuildBanner \/><\/Contain>/);
  assert.match(read("./SessionGate.jsx"), /<Contain name="[^"]+"><NoPasswordBanner \/><\/Contain>/);
  const files = firstLoad("src/main.jsx");
  assert.ok(files.includes("src/components/Contain.jsx"));
  assert.deepEqual(files.filter((f) => /KillSwitch|ErrorBoundary/.test(f)), []);
});

test("what is shown after a crash", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const parts = await vite.ssrLoadModule("/src/components/ErrorBoundary.jsx");
    // The boundary a wrapper returns, as if its children had just thrown.
    const crashed = (Wrapper, props = {}, error = new Error("x is not a function")) => {
      const element = Wrapper({ ...props, children: "still fine" });
      const boundary = new parts.default(element.props);
      boundary.state = parts.default.getDerivedStateFromError(error);
      return renderToString(boundary.render()).replaceAll("<!-- -->", "");
    };

    await t.test("a tab says which one, and that Emergency stop still works", () => {
      assert.match(crashed(parts.TabBoundary, { name: "Journal" }), /Journal stopped working.*Emergency stop and the other pages still work.*x is not a function.*Try again/s);
    });
    await t.test("the whole app still offers Emergency stop", () => {
      assert.match(crashed(parts.AppBoundary), /The dashboard stopped working.*>Emergency stop<\/button>.*Reload the app/s);
    });
    await t.test("Emergency stop never hides that it may have worked", () => {
      assert.match(crashed(parts.KillBoundary), /may have gone through.*Show Emergency stop again/s);
    });
    await t.test("anything thrown counts, even null", () => {
      for (const odd of [null, undefined, "text", {}]) assert.match(crashed(parts.TabBoundary, { name: "Chart" }, odd), /Chart stopped working/);
    });
    await t.test("no error: the content itself", () => {
      const element = parts.TabBoundary({ name: "Chart", children: "still fine" });
      assert.equal(renderToString(React.createElement(parts.default, element.props)), "still fine");
    });
  } finally {
    await vite.close();
  }
});

test("Emergency stop stays in reach on a scrolled page, and nothing is pinned over it", () => {
  const css = readFileSync(new URL("../operator.css", import.meta.url), "utf8").replace(/\/\*.*?\*\//gs, "");
  const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, sel, body]) => [sel.trim(), body]);
  const bar = rules.filter(([sel]) => /(^|\s|,)\.operator-toolbar$/.test(sel) && !sel.startsWith(".layout-chart"));
  const positions = bar.flatMap(([, body]) => [...body.matchAll(/position:\s*(\w+)/g)].map((m) => m[1]));
  assert.deepEqual(positions, ["sticky"], "no screen width takes the bar out of view again");
  for (const [, body] of rules.filter(([sel]) => sel === ".stale-build")) assert.doesNotMatch(body, /sticky|fixed/);
  // Where the whole dashboard broke, it comes before anything that could push it down.
  const source = readFileSync(new URL("./ErrorBoundary.jsx", import.meta.url), "utf8");
  const app = source.slice(source.indexOf("export function AppBoundary"));
  assert.ok(app.indexOf("<KillSwitch />") > 0 && app.indexOf("<KillSwitch />") < app.indexOf("<p>"));
});
