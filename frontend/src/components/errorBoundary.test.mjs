// The error boundary keeps a display error where it happened. The server
// renderer can't recover from a throw, so the caught state is set by hand here; the real
// crash was tried in a browser.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { firstLoad } from "../firstLoad.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const app = readFileSync(new URL("../App.jsx", import.meta.url), "utf8");

test("each part of the app is contained", () => {
  const tabs = app.slice(app.indexOf("<TabBoundary"), app.indexOf("</TabBoundary>"));
  assert.match(tabs, /^<TabBoundary key=\{`\$\{tab\}-\$\{lists\}`\} name=\{NAV_LABELS\[tab\]\} pause=\{tab === "Strategies"\}>/, "another tab starts clean");
  for (const name of ["ChartWorkspace", "Dashboard", "PositionsTab", "StrategiesTab", "AllocationTab", "CalendarTab", "ApiTab"]) {
    assert.equal(app.split(`<${name}`).length - 1, 1, name);
    assert.ok(tabs.includes(`<${name}`), `${name} is inside the tab boundary`);
  }
  assert.match(app, /return <AppBoundary><Shell \/><\/AppBoundary>;/);
  // Everything drawn around the tabs.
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
  assert.deepEqual(files.filter((f) => /ErrorBoundary/.test(f)), []);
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

    await t.test("a tab says which one, that the rest works, and where to close a trade", () => {
      assert.match(crashed(parts.TabBoundary, { name: "Journal" }), /Journal stopped working.*The other pages still work.*To close an open trade, use Alpaca\..*x is not a function.*Try again/s);
    });
    await t.test("the Strategies page: a pause for all, since its cards hold every Pause button", () => {
      const html = crashed(parts.TabBoundary, { name: "Strategies", pause: true });
      assert.match(html, /Strategies stopped working.*Try again.*>Pause all strategies<\/button>.*To close an open trade, use Alpaca\./s);
      assert.doesNotMatch(crashed(parts.TabBoundary, { name: "Journal" }), /Pause all/);
    });
    await t.test("the whole app: a reload, a pause for all, and where to close a trade", () => {
      assert.match(crashed(parts.AppBoundary), /The dashboard stopped working.*Reload the app.*>Pause all strategies<\/button>.*To close an open trade, use Alpaca\. Pause first\./s);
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

test("no trace of Emergency stop: no button, no text, no request", () => {
  const src = fileURLToPath(new URL("..", import.meta.url));
  const files = readdirSync(src, { recursive: true }).filter((f) => /\.(jsx?|css)$/.test(f) && !f.startsWith("redesign"));
  assert.ok(files.length > 50);
  for (const f of files) assert.doesNotMatch(readFileSync(new URL(f, new URL("..", import.meta.url)), "utf8"), /kill|emergency|flatten/i, f);
});

test("Pause all strategies is only on the error screens", () => {
  const src = new URL("..", import.meta.url);
  const users = readdirSync(fileURLToPath(src), { recursive: true }).filter((f) => /\.jsx$/.test(f) && readFileSync(new URL(f, src), "utf8").includes("<PauseAll"));
  assert.deepEqual(users, ["components/ErrorBoundary.jsx"]);
});

test("the Strategies page locks the buttons of one strategy, never of all", () => {
  const tab = readFileSync(new URL("./StrategiesTab.jsx", import.meta.url), "utf8");
  assert.match(tab, /busy=\{busy\[s\.key\] === "pause" \|\| \(busy\[s\.key\] === "start" && !isOn\(s\)\)\}/);
  assert.doesNotMatch(tab, /setBusy\((true|false)\)/);
});
