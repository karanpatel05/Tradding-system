// Smoke render for the chart's strategy P&L overlay (ADR-0028): PriceChart renders on the
// server with realistic candles and every overlay state, without throwing, and shows the
// badge, strike/breakeven lines, entry marker and P&L pane only when they apply.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));
const t0 = Date.parse("2026-12-28T15:00:00Z");
const BARS = Array.from({ length: 60 }, (_, i) => {
  const base = 520 + Math.sin(i / 6) * 0.8;
  return { time: t0 + i * 60e3, open: base, high: base + 0.3, low: base - 0.3, close: base + 0.1, volume: 1000 + i * 10, session: "2026-12-28" };
});
const QQQ = {
  key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", state: "open", day: "2026-12-28",
  entry_time: "2026-12-28T15:30:12Z", close_time: "2026-12-28T21:00:00Z",
  pnl: { open: 12.5, realized: -0.32, total: 12.18, approximate: false, reason: null },
  lines: [
    { price: 520, kind: "short", label: "Short 520 P" },
    { price: 519, kind: "long", label: "Long 519 P" },
    { price: 519.62, kind: "breakeven", label: "Breakeven 519.62" },
  ],
  series: Array.from({ length: 25 }, (_, i) => ({ t: new Date(t0 + (31 + i) * 60e3).toISOString(), total: (i - 10) * 1.5 })),
};
const NONE = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", state: "no_position", pnl: null, lines: [], series: [], entry_time: null };

test("chart overlay renders in every state", async (t) => {
  const vite = await createServer({ root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true, include: [] } });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const { default: PriceChart } = await vite.ssrLoadModule("/src/components/charts/PriceChart.jsx");
    const { DEFAULT_SETTINGS } = await vite.ssrLoadModule("/src/components/charts/controls/SettingsDialogs.jsx");
    const render = (symbol, overlay) => renderToString(React.createElement(PriceChart, {
      pane: { symbol, interval: "1m", studies: [], group: "" }, paneId: "p0", bars: BARS, tool: "Crosshair",
      drawingProps: {}, onRemove() {}, onEditStudy() {}, position: null, live: true,
      settings: DEFAULT_SETTINGS, onSettings() {}, alerts: [], resetToken: 0, onContextMenu() {}, overlay,
    })).replace(/<!-- -->/g, "");
    await t.test("open: badge, strike/breakeven lines, entry marker, P&L pane", () => {
      const html = render("QQQ", { overlay: { symbol: "QQQ", strategies: [QQQ] }, error: null, missing: false });
      assert.match(html, /QQQ Credit Spread: \+\$12\.18/);
      assert.match(html, /Short 520 P/);
      assert.match(html, /Breakeven 519\.62/);
      assert.match(html, />Entry</);
      assert.match(html, /fill="rgba\(180,180,188,\.07\)"/, "risk band drawn");
      assert.match(html, />Entry (<!-- -->)?\d\d:\d\d</, "entry time on the time axis");
      assert.match(html, />520 S</);
      assert.match(html, /P&amp;L today/);
    });
    await t.test("approximate and unknown totals", () => {
      assert.match(render("QQQ", { overlay: { symbol: "QQQ", strategies: [{ ...QQQ, pnl: { ...QQQ.pnl, approximate: true } }] } }), /≈\+\$12\.18/);
      const html = render("QQQ", { overlay: { symbol: "QQQ", strategies: [{ ...QQQ, pnl: { open: null, realized: 0, total: null, approximate: false, reason: "short leg has no mark" } }] } });
      assert.match(html, /QQQ Credit Spread: —/);
      assert.match(html, /short leg has no mark/);
    });
    await t.test("provisional overnight and the shares banner badge", () => {
      const html = render("QQQ", { overlay: { symbol: "QQQ", strategies: [{ ...QQQ, state: "expiring", lines: [], banner: "shares",
        pnl: { ...QQQ.pnl, provisional: true } }] } });
      assert.match(html, /· provisional/);
      assert.match(html, /Shares open/);
      assert.doesNotMatch(html, /Short 520 P/);
    });
    await t.test("no position: the badge only", () => {
      const html = render("XSP", { overlay: { symbol: "XSP", strategies: [NONE] } });
      assert.match(html, /XSP Iron Fly: no position today/);
      assert.doesNotMatch(html, /P&amp;L today|>Entry</);
    });
    await t.test("SPX / no overlay / endpoint missing: nothing added", () => {
      for (const overlay of [{ overlay: { symbol: "SPX", strategies: [] } }, { overlay: null, missing: true }, null]) {
        const html = render("SPX", overlay);
        assert.doesNotMatch(html, /cx-pnl-badge|P&amp;L today/);
      }
    });
    await t.test("a failed read with nothing yet says so", () => {
      assert.match(render("QQQ", { overlay: null, error: "Overlay unavailable" }), /Strategy P&amp;L: —/);
    });
  } finally {
    await vite.close();
  }
});

test("search offers XSP and SPX, with an Indices filter", async () => {
  const { searchCatalog } = await import("./components/charts/controls/catalog.js");
  assert.equal(searchCatalog("XSP")[0].symbol, "XSP");
  assert.equal(searchCatalog("SPX")[0].symbol, "SPX");
  assert.deepEqual(searchCatalog("", "Indices").map((c) => c.symbol), ["XSP", "SPX"]);
  assert.ok(searchCatalog("", "Stocks").every((c) => c.type === "Stock"));
});
