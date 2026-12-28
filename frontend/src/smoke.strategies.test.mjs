// Smoke render for the redesigned Strategies list and Details (P3): each piece renders once
// on the server without throwing, with realistic directory rows (on, off, blocked, external,
// with and without fund sizing). Same Vite SSR pattern as smoke.render.test.mjs; effects
// (fetches) don't run, so StrategiesTab/StrategyDetail render their loading states.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));

const sizing = { applies_to_allocated_capital: false, amount: 64009.63, percent: 50, units: 1, unit_label: "fly",
  basis: "today", rule: { per_unit: 3000, max_units: 1 } };
const base = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", ready: true, category: "Options · 0DTE iron fly",
  universe: ["XSP"], description: "Sells an at-the-money iron fly at 09:45 ET.", sizing, month_pnl: 2610.4, year_pnl: 2610.4,
  execution: "Alpaca live", session: { phase: "idle", realized_pnl: 0 } };
const ROWS = {
  on: { ...base, running: true, controls: { state: "running", label: "Running", running: true, can_start: false, can_pause: true } },
  off: { ...base, running: false, controls: { state: "paused", label: "Paused", running: false, can_start: true, can_pause: false } },
  blocked: { ...base, controls: { state: "blocked", label: "Blocked", running: false, can_start: false, can_pause: false, blocked_reason: "Awaiting settlement" } },
  external: { ...base, key: "qqq_credit_spread", name: "QQQ", external_runner: true, controls: { state: "external", label: "External", running: false } },
  unsized: { ...base, key: "other", sizing: null, capital_allocation: 5000, month_pnl: null, year_pnl: null },
};
const RECORD = { source: "sessions", win_rate: 0.87, wins: 13, count: 15, max_drawdown: -3466.58, net_pnl: 21105.43 };
const noop = () => {};

test("redesigned Strategies pieces render without throwing", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const render = async (path, props) => {
      const mod = await vite.ssrLoadModule(path);
      return renderToString(React.createElement(mod.default, props));
    };
    for (const [name, s] of Object.entries(ROWS)) {
      await t.test(`StrategyListCard (${name})`, async () => {
        const html = await render("/src/components/StrategyListCard.jsx",
          { s, record: RECORD, onTurnOn: noop, onTurnOff: noop, onDetails: noop, onEditCap: noop, onOpenPositions: noop });
        assert.ok(html.includes(s.name));
        assert.ok(!/Legs today|Net credit received|Daily-loss limit/.test(html), "list card shows no live/risk figures");
        // Wired from App: the card links to Positions (not for an external runner).
        assert.equal(/Today(&#x27;|')s position/.test(html), !s.external_runner);
      });
    }
    await t.test("StrategyListCard without a Positions callback shows no dead link", async () => {
      const html = await render("/src/components/StrategyListCard.jsx",
        { s: ROWS.on, record: RECORD, onTurnOn: noop, onTurnOff: noop, onDetails: noop, onEditCap: noop });
      assert.ok(!/Today(&#x27;|')s position/.test(html));
    });
    await t.test("a strategy that is on has a Pause button; one holding a position says how to close it", async () => {
      const card = (s) => render("/src/components/StrategyListCard.jsx", { s, record: null, onTurnOn: noop, onTurnOff: noop });
      assert.match(await card(ROWS.on), /<button[^>]*aria-label="Pause XSP 0DTE Iron Fly"[^>]*>Pause<\/button>/);
      assert.doesNotMatch(await card(ROWS.off), />Pause<\/button>/);
      assert.match(await card({ ...ROWS.on, holdings: { open_legs: 2 } }), /press Pause first, then close it at Alpaca/);
      assert.doesNotMatch(await card({ ...ROWS.on, holdings: { open_legs: 0 } }), /close it at Alpaca/);
    });
    await t.test("StrategySwitch on and off", async () => {
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.on }), /role="switch"[^>]*aria-checked="true"/);
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.off }), /aria-checked="false"/);
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.blocked }), /disabled=""/);
    });
    await t.test("StrategiesTab (loading)", async () => {
      assert.ok((await render("/src/components/StrategiesTab.jsx", { focus: null, onFocusHandled: noop, onOpenAllocation: noop, onOpenPositions: noop })).length > 0);
    });
    await t.test("The range-edge card can't send anything", async () => {
      const { default: Card } = await vite.ssrLoadModule("/src/components/RangeEdgeCard.jsx");
      const opened = () => {};
      const buttons = [];
      const walk = (n) => {
        if (Array.isArray(n)) return n.forEach(walk);
        if (!n?.props) return;
        assert.equal(typeof n.type, "string", "plain elements only: no component that could load or send");
        const handlers = Object.keys(n.props).filter((k) => /^on[A-Z]/.test(k));
        if (n.type === "button") buttons.push([n.props, handlers]);
        else assert.deepEqual(handlers, []);
        walk(n.props.children);
      };
      walk(Card({ onOpenBacktests: opened }));
      assert.equal(buttons.length, 2);
      const [[sw, swHandlers], [link, linkHandlers]] = buttons;
      assert.equal(sw.role, "switch");
      assert.equal(sw.disabled, true);
      assert.equal(sw["aria-checked"], false);
      assert.deepEqual(swHandlers, []);
      assert.deepEqual(linkHandlers, ["onClick"]);
      assert.equal(link.onClick, opened);
      const source = await readFile(new URL("./components/RangeEdgeCard.jsx", import.meta.url), "utf8");
      const imports = [...source.matchAll(/^import .*$/gm)].map((m) => m[0]);
      assert.ok(imports.length && imports.every((l) => /^import "\.\/[\w-]+\.css";$/.test(l)), "styles are its only imports");
      assert.doesNotMatch(source, /fetch|XMLHttpRequest|WebSocket|sendBeacon/);
      const html = await render("/src/components/RangeEdgeCard.jsx", { onOpenBacktests: opened });
      assert.match(html, /Not trading\. This strategy is still being built and can(&#x27;|')t be switched on yet\./);
    });
    await t.test("StrategiesTab shows the range-edge card once, and leaves the rest as it was", async () => {
      const { api } = await vite.ssrLoadModule("/src/api.js");
      const { default: Tab } = await vite.ssrLoadModule("/src/components/StrategiesTab.jsx");
      const realFetch = globalThis.fetch;
      const page = async (strategies) => {
        globalThis.fetch = async () => new Response(JSON.stringify({ strategies }), { headers: { "content-type": "application/json" } });
        await api.strategiesCache.load({ force: true });
        return renderToString(React.createElement(Tab, { onOpenAllocation: noop, onOpenPositions: noop, onOpenBacktests: noop }));
      };
      const cards = (html) => html.match(/<article.*?<\/article>/gs) || [];
      const names = (html) => cards(html).map((c) => /<h3[^>]*>(.*?)<\/h3>/.exec(c)[1]);
      const qqq = { ...ROWS.off, key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread" };
      const real = { ...ROWS.off, key: "qqq_range_edge", name: "QQQ range-edge" };
      try {
        const now = await page([ROWS.on, qqq]);
        assert.deepEqual(names(now), [ROWS.on.name, qqq.name, "QQQ range-edge spread $1"]);
        assert.match(now.replace(/<!-- -->/g, ""), /1 of 2 on/);
        const later = await page([ROWS.on, qqq, real]);
        assert.deepEqual(names(later), [ROWS.on.name, qqq.name, real.name]);
        assert.deepEqual(cards(later).slice(0, 2), cards(now).slice(0, 2), "the other cards don't change");
        // Listed but not ready yet: the server's own "in development" line is enough.
        assert.deepEqual(names(await page([ROWS.on, qqq, { ...real, ready: false }])), [ROWS.on.name, qqq.name]);
        assert.deepEqual(names(await page([])), []);
      } finally {
        globalThis.fetch = realFetch;
        api.strategiesCache.clear();
      }
    });
    await t.test("range-edge's first version: its reason in plain text, no usable switch, the other cards as before", async () => {
      const reason = "Not finished: made-up reason.";
      const edge = { ...ROWS.blocked, key: "qqq_range_edge", name: "QQQ range-edge", execution: "Not connected", month_pnl: 0, year_pnl: 0,
        controls: { ...ROWS.blocked.controls, blocked_reason: reason },
        sizing: { method: "none", editable: false, applies_to_allocated_capital: false, amount: 0, units: 0, unit_label: "spread", rule: null } };
      const card = (s) => render("/src/components/StrategyListCard.jsx", { s, record: null, onTurnOn: noop, onTurnOff: noop, onDetails: noop, onEditCap: noop, onOpenPositions: noop });
      const html = await card(edge);
      assert.ok(html.includes(`<p class="sr-blocked">${reason}</p>`));
      assert.match(html, /role="switch"[^>]*aria-checked="false"[^>]*disabled=""/);
      assert.doesNotMatch(html, /Daily cap|Edit</, "no share and no cap to edit");
      assert.doesNotMatch(await card(ROWS.blocked), /sr-blocked/);
      const { executionsOf } = await vite.ssrLoadModule("/src/components/rangeEdge.js");
      assert.deepEqual(executionsOf([ROWS.on, edge]), ["Alpaca live"]);
      // The page itself: exactly one range-edge card once the server lists it, never none and never two.
      const { api } = await vite.ssrLoadModule("/src/api.js");
      const { default: Tab } = await vite.ssrLoadModule("/src/components/StrategiesTab.jsx");
      const realFetch = globalThis.fetch;
      const page = async (strategies) => {
        globalThis.fetch = async () => new Response(JSON.stringify({ strategies }), { headers: { "content-type": "application/json" } });
        await api.strategiesCache.load({ force: true });
        return renderToString(React.createElement(Tab, { onOpenAllocation: noop, onOpenPositions: noop })).replace(/<!-- -->/g, "");
      };
      const cards = (html) => html.match(/<article.*?<\/article>/gs) || [];
      try {
        const qqq = { ...ROWS.on, key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread" };
        const before = await page([ROWS.off, qqq]);
        const listed = await page([ROWS.off, qqq, edge]);
        assert.equal(cards(listed).length, 3);
        assert.equal(cards(listed).filter((c) => /range-edge/i.test(c)).length, 1);
        assert.ok(cards(listed)[2].includes(reason));
        assert.deepEqual(cards(listed).slice(0, 2), cards(before).slice(0, 2), "XSP and QQQ as before");
        // Before: #295's display-only card. After: only the server's, in the same render.
        assert.deepEqual([before, listed].map((h) => cards(h).filter((c) => /range-edge/i.test(c)).length), [1, 1]);
        assert.match(cards(before)[2], /still being built/);
        assert.doesNotMatch(listed, /still being built/);
        for (const html of [before, listed]) assert.match(html, /1 of 2 on · Alpaca live ·/);
        assert.match(await page([ROWS.off, qqq, { ...edge, controls: ROWS.off.controls }]), /1 of 3 on/);
      } finally {
        globalThis.fetch = realFetch;
        api.strategiesCache.clear();
      }
      const { hasPerformanceOverview } = await vite.ssrLoadModule("/src/components/strategyUi.jsx");
      assert.ok(hasPerformanceOverview(edge.key), "its Backtests view offers no Run button");
    });
    await t.test("StrategyDetail (loading) and its tab mapping", async () => {
      assert.ok((await render("/src/components/StrategyDetail.jsx", { keyName: "xsp_iron_fly", summary: ROWS.on, record: RECORD, onBack: noop })).length > 0);
      const { tabOf } = await vite.ssrLoadModule("/src/components/StrategyDetail.jsx");
      assert.equal(tabOf("overview"), "rules");
      assert.equal(tabOf("backtests"), "backtests");
      assert.equal(tabOf("performance"), "performance");
      assert.equal(tabOf(undefined), "rules");
    });
  } finally {
    await vite.close();
  }
});
