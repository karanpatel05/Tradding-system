// Smoke render for the Journal's strategy-wise P&L: the page itself, a day cell for
// All and for one strategy (with and without the server's split), and the day breakdown.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));

const ROW = { date: "2026-12-22", realized_pnl: 80, trade_count: 6, open_count: 0, by_strategy: [
  { key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", pnl: 120, status: "settled" },
  { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", pnl: -40, status: "provisional", provisional_pnl: -40 },
] };
const OLD = { date: "2026-12-21", realized_pnl: 10, trade_count: 2, open_count: 1 };

test("Journal pieces render with realistic and older data", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const mod = await vite.ssrLoadModule("/src/components/CalendarTab.jsx");
    const html = (el) => renderToString(React.createElement(...el));
    await t.test("page", () => assert.ok(html([mod.default, {}]).length > 0));
    await t.test("cell, All, with split", () => {
      const out = html([mod.DayCell, { day: 22, dateStr: "2026-12-22", row: ROW, filter: "all" }]);
      assert.match(out, /QQQ/);
      assert.match(out, /XSP/);
      assert.match(out, /prov\./);
    });
    await t.test("cell, one strategy", () => {
      const out = html([mod.DayCell, { day: 22, dateStr: "2026-12-22", row: ROW, filter: "qqq_credit_spread" }]);
      assert.match(out, /\+\$120\b/);
      assert.doesNotMatch(out, /XSP/);
    });
    await t.test("cell, older server (no split)", () => {
      const out = html([mod.DayCell, { day: 21, dateStr: "2026-12-21", row: OLD, filter: "all" }]);
      assert.match(out, /\+\$10\b/);
    });
    await t.test("day breakdown", () => {
      const out = html([mod.StrategyBreakdown, { detail: ROW }]);
      assert.match(out, /QQQ First-Hour Credit Spread/);
      assert.match(out, /Provisional/);
      assert.match(out, /\+\$120\.00/);
      assert.match(out, /−\$40\.00/);
      assert.equal(html([mod.StrategyBreakdown, { detail: OLD }]), "");
    });
  } finally {
    await vite.close();
  }
});
