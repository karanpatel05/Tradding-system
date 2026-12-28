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
    await t.test("a QQQ card names the contracts it holds, also without prices or updates; XSP's card doesn't", async () => {
      const leg = (strike, side) => ({ symbol: `QQQ261228P00${strike}000`, side, quantity: 1, mark: null, entry_price: null });
      const s = { ...ROWS.on, key: "qqq_range_edge", name: "QQQ range-edge", holdings: { open_legs: 2 } };
      const card = (row, live) => render("/src/components/StrategyListCard.jsx", { s: row, record: null, onTurnOn: noop, onTurnOff: noop, live }).then((h) => h.replace(/<!-- -->/g, ""));
      const rows = { qqq_range_edge: { positions: [leg(517, "long"), leg(518, "short")] } };
      const html = await card(s, { snapshot: { strategies: rows }, error: false, receivedAt: 1 });
      assert.match(html, /QQQ range-edge holds now.*<b>Sold 1<\/b> QQQ 518 put.*expires Dec 28, 2026.*<b>Bought 1<\/b> QQQ 517 put.*close these two as one order/s);
      assert.doesNotMatch(html, /can&#x27;t update/);
      assert.match(await card(s, { snapshot: { strategies: rows }, error: true, receivedAt: Date.parse("2026-12-28T15:31:00Z") }), /Sold 1.*from 10:31 ET/s);
      assert.match(await card(s, { snapshot: { strategies: {} }, error: false }), /can&#x27;t tell right now what this strategy holds/);
      assert.doesNotMatch(await card({ ...s, key: "xsp_iron_fly" }, { snapshot: { strategies: {} }, error: false }), /can&#x27;t tell|holds now/);
      // Closed at Alpaca, but the closes can't be counted: both legs are still listed, and gone.
      const waiting = { closed_outside: true, closed_outside_booked: false };
      const unsure = { snapshot: { strategies: { qqq_range_edge: { ...rows.qqq_range_edge, ...waiting } } }, error: false };
      for (const row of [s, { ...s, session: waiting }, { ...s, session: waiting, status: "exiting", controls: { ...s.controls, state: "managing_exits" } }]) {
        const said = await card(row, unsure);
        assert.match(said, /still listed, may be closed.*Sold 1<\/b> QQQ 518 put.*class="re-warn"[^>]*>Closed at Alpaca.*may no longer be held: check Alpaca before you close anything/s);
        assert.doesNotMatch(said, /holds now|still held|close these two|close it at Alpaca/);
      }
      const booked = await card({ ...s, holdings: { open_legs: 0 }, session: { closed_outside: true } }, { snapshot: { strategies: { qqq_range_edge: { closed_outside: true, positions: [] } } }, error: false });
      assert.match(booked, /Closed at Alpaca, and booked/);
      assert.doesNotMatch(booked, /still listed|holds now/);
    });
    await t.test("range-edge lines: off, on and moved, no room, unknown", async () => {
      const { default: RangeEdgeLines } = await vite.ssrLoadModule("/src/components/RangeEdgeNotes.jsx");
      const lines = (props) => renderToString(React.createElement(RangeEdgeLines, props)).replace(/<!-- -->/g, "").replace(/<[^>]+>/g, " ");
      const pair = { key: "qqq_both", known: true, limit: 3, follows_main: false, used_by_main: 1, room: 2, max_loss_today: 240 };
      const priceRecord = { days: 7, to: "2027-01-21", gap_cents: 1.4, no_credit_days: 2, not_comparable: 1 };
      assert.match(lines({ s: ROWS.blocked, pair, priceRecord }), /at most 3 spreads per day\..*\$240\.00.*7 days to Jan 21, 2027.*1\.4¢ below.*2 days couldn/s);
      const on = lines({ s: { ...ROWS.on, session: { moved_by: 1 } }, pair: { ...pair, limit: 1, room: 0 }, priceRecord });
      assert.match(on, /one strike further out.*No room today/s);
      assert.doesNotMatch(on, /Real prices/, "the price record shows only while it is off");
      const off = lines({ s: ROWS.off, pair: { ...pair, limit: 1, room: 0 }, priceRecord });
      assert.match(off, /trades only on days the main spread doesn.*raise the limit for both/s);
      assert.doesNotMatch(off, /No room today/, "no room is said only while it is on");
      assert.doesNotMatch(lines({ s: ROWS.off, pair, priceRecord }), /raise the limit/);
      assert.match(on, /No room today.*raise the limit for both/s);
      assert.doesNotMatch(off, /Change the limit/, "no dead link");
      assert.match(lines({ s: ROWS.off, pair, onEditLimit: noop }), /Change the limit/);
      assert.match(lines({ s: ROWS.on, pair: { ...pair, known: false, limit: null, room: null, max_loss_today: null } }), /unknown right now.*unknown/s);
      assert.equal(lines({ s: ROWS.on, pair: null, priceRecord: null }), "");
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
