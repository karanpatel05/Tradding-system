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
const NOOPS = { onOpenStrategy() {}, onOpenStrategies() {}, onOpenAllocation() {}, onOpenPositions() {}, onConnections() {} };

const PAGES = [
  ["/src/components/PositionsTab.jsx", { onOpenStrategy() {} }],
];
test("Positions renders without throwing", async (t) => {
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
    await t.test("fees line: a QQQ day reconciles, marked (est.)", async () => {
      const React = (await import("react")).default;
      const { renderToString } = (await import("react-dom/server")).default;
      const { FeesLine } = await vite.ssrLoadModule("/src/components/PositionsTab.jsx");
      const row = { realized_pnl: -25.16, unrealized_pnl: 0, fees: 0.16, fees_status: "estimated", gross_realized: -25,
        fees_to_close_est: 0, positions: [], closed_positions: [{ symbol: "QQQ261224P00521000" }] };
      const html = renderToString(React.createElement(FeesLine, { data: row })).replace(/<!-- -->/g, "");
      assert.match(html, /gross <b[^>]*>−\$25\.00<\/b> · fees <b>\$0\.16 \(est\.\)<\/b> · net <b[^>]*>−\$25\.16<\/b>/);
      assert.doesNotMatch(html, /fees to close/, "no open legs: no close estimate");
      const open = renderToString(React.createElement(FeesLine, { data: { ...row, positions: [{ symbol: "X" }], fees_to_close_est: 0.08 } })).replace(/<!-- -->/g, "");
      assert.match(open, /est\. fees to close <b>\$0\.08 \(est\.\)<\/b>/);
      const held = renderToString(React.createElement(FeesLine, { data: { ...row, positions: [{ symbol: "X" }], fees_to_close_est: 0 } })).replace(/<!-- -->/g, "");
      assert.doesNotMatch(held, /fees to close/, "0 to close (held to expiry / cash-settled): not shown");
      assert.equal(renderToString(React.createElement(FeesLine, { data: { realized_pnl: -25.16 } })), "", "no fees from the server: nothing");
      assert.equal(renderToString(React.createElement(FeesLine, { data: { realized_pnl: 0, fees: 0, fees_status: "actual", positions: [], closed_positions: [] } })), "", "no trades today: no line of zeros");
    });
    await t.test("price unknown: the leg, and the strategy's realized line", async () => {
      const { UnpricedLine } = await vite.ssrLoadModule("/src/components/PositionsTab.jsx");
      const { StrategyLegs } = await vite.ssrLoadModule("/src/components/LiveStrategyPositions.jsx");
      const html = (c, props) => renderToString(React.createElement(c, props)).replace(/<!-- -->/g, "");
      const leg = { symbol: "QQQ261228P00520000", side: "short", quantity: 1, entry_price: 0.4, exit_price: null, realized_pnl: null, price_unknown: true };
      const data = { realized_pnl: null, unrealized_pnl: 0, unpriced_count: 1, positions: [], closed_positions: [leg] };
      assert.equal(html(StrategyLegs, { strategy: { name: "QQQ" }, data }).match(/price unknown/g).length, 2);
      assert.match(html(UnpricedLine, { data }), /Realized today: 1 trade, price unknown/);
      assert.match(html(UnpricedLine, { data: { ...data, realized_pnl: 12 } }), /Realized today: excludes 1 trade, price unknown/);
      assert.equal(html(UnpricedLine, { data: { realized_pnl: 0, unpriced_count: 0 } }), "");
    });
  } finally {
    await vite.close();
  }
});
