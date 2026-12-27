// Smoke render for the redesigned Strategies list and Details (P3): each piece renders once
// on the server without throwing, with realistic directory rows (on, off, blocked, external,
// with and without fund sizing). Same Vite SSR pattern as smoke.render.test.mjs; effects
// (fetches) don't run, so StrategiesTab/StrategyDetail render their loading states.
import assert from "node:assert/strict";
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
    await t.test("StrategySwitch on and off", async () => {
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.on }), /role="switch"[^>]*aria-checked="true"/);
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.off }), /aria-checked="false"/);
      assert.match(await render("/src/components/StrategySwitch.jsx", { s: ROWS.blocked }), /disabled=""/);
    });
    await t.test("StrategiesTab (loading)", async () => {
      assert.ok((await render("/src/components/StrategiesTab.jsx", { focus: null, onFocusHandled: noop, onOpenAllocation: noop, onOpenPositions: noop })).length > 0);
    });
    await t.test("the server's reason a strategy can't be turned on is plain text on its card", async () => {
      const html = await render("/src/components/StrategyListCard.jsx", { s: ROWS.blocked, record: null, onTurnOn: noop, onTurnOff: noop });
      assert.match(html, /<p class="sr-blocked">Awaiting settlement<\/p>/);
      assert.doesNotMatch(await render("/src/components/StrategyListCard.jsx", { s: ROWS.off, record: null, onTurnOn: noop, onTurnOff: noop }), /sr-blocked/);
    });
    await t.test("range-edge lines: off, on and moved, no room, unknown", async () => {
      const { RangeEdgeLines } = await vite.ssrLoadModule("/src/components/RangeEdgeNotes.jsx");
      const lines = (props) => renderToString(React.createElement(RangeEdgeLines, props)).replace(/<!-- -->/g, "").replace(/<[^>]+>/g, " ");
      const pair = { key: "qqq_both", known: true, limit: 3, follows_main: false, used_by_main: 1, room: 2, max_loss_today: 240 };
      const priceRecord = { days: 7, to: "2027-01-21", gap_cents: 1.4, no_credit_days: 2, not_comparable: 1 };
      assert.match(lines({ s: ROWS.blocked, pair, priceRecord }), /At most 3 spreads per day\..*\$240\.00.*7 days to Jan 21, 2027.*1\.4¢ below.*2 days couldn/s);
      const on = lines({ s: { ...ROWS.on, session: { moved_by: 1 } }, pair: { ...pair, limit: 1, room: 0 }, priceRecord });
      assert.match(on, /one strike further out.*No room today/s);
      assert.doesNotMatch(on, /Real prices/, "the price record shows only while it is off");
      assert.match(lines({ s: ROWS.on, pair: { ...pair, known: false, limit: null, room: null, max_loss_today: null } }), /Unknown right now.*unknown/s);
      assert.equal(lines({ s: ROWS.on, pair: null, priceRecord: null }), "");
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
