// Smoke render: each top-level page renders once on the server without throwing.
// Catches a render-time ReferenceError (an undefined name) or a crash on empty data,
// which the build does not: Vite doesn't check that names exist. Effects (fetches,
// sockets, timers) don't run in a server render, so no backend is needed.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));

// Realistic data, so code behind "if there is a value" runs too (the 12-23 black screen
// only happened with an account balance present).
const ACCOUNT = { net_liquidation: 128019.26, total_cash: 90000.5, buying_power: 250000, currency: "USD" };
const SNAPSHOT = { account: ACCOUNT, positions: [], strategies: [], market_status: null };
const NOOPS = { onOpenStrategy() {}, onOpenStrategies() {}, onOpenAllocation() {}, onOpenPositions() {}, onConnections() {}, onNavigate() {} };

const PAGES = [
  ["/src/components/Dashboard.jsx", { snapshot: SNAPSHOT, account: ACCOUNT, accountError: null, feedConnected: true, ...NOOPS }],
  ["/src/components/Dashboard.jsx", { snapshot: null, account: null, accountError: "offline", feedConnected: false,
    onOpenStrategy() {}, onOpenStrategies() {}, onOpenAllocation() {}, onOpenPositions() {}, onConnections() {} }],
  ["/src/components/PositionsTab.jsx", { onOpenStrategy() {} }],
  ["/src/components/StrategiesTab.jsx", { focus: null, onFocusHandled() {}, onOpenAllocation() {} }],
  ["/src/components/StrategiesTab.jsx", { focus: { compare: "all" }, onFocusHandled() {} }],
  ["/src/components/StrategiesTab.jsx", { focus: { compare: "spx_5w" }, onFocusHandled() {} }],
  ["/src/components/AllocationTab.jsx", {}],
  ["/src/components/BacktestsTab.jsx", { state: { data: null, error: null, retry() {} }, onBack() {} }],
  ["/src/components/CalendarTab.jsx", {}],
  ["/src/components/ApiTab.jsx", { onChange() {} }],
  ["/src/components/TodaySchedule.jsx", { strategies: [{ key: "x", name: "X", ready: true, controls: { state: "running", label: "Running", running: true }, session: { phase: "in_position" } }], onOpenStrategy() {} }],
  ["/src/components/SystemHealth.jsx", { rows: [{ key: "broker", label: "Broker", tone: "ok", text: "Alpaca live · ok", link: "API" }], onOpen() {} }],
  ["/src/components/SystemDot.jsx", { feedConnected: true, onOpen() {} }],
];

test("every top-level page renders without throwing", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] }, // no dependency pre-bundling in a test
  });
  try {
    // React itself is loaded by Node (CommonJS); Vite externalizes it for the pages too.
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    for (const [i, [path, props]] of PAGES.entries()) {
      await t.test(`${path} (case ${i + 1})`, async () => {
        const mod = await vite.ssrLoadModule(path);
        const html = renderToString(React.createElement(mod.default, props));
        assert.ok(html.length > 0, `${path} rendered nothing`);
      });
    }
  } finally {
    await vite.close();
  }
});
