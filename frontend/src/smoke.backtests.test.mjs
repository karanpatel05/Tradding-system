// Render checks for the Backtests tab: the full comparison and each state without data.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const root = fileURLToPath(new URL("..", import.meta.url));

// Invented figures, small enough to check by eye.
const row = (strategy, name, underlying, months, extra = {}) => ({
  strategy, name, underlying, config: "Rules of " + name, fills: "Entry bar price, gross", note: "Caveat of " + name, flag: null,
  stats: { days: 40, total: 100, win_pct: 60, win_streak: 5, loss_streak: 2, avg_day: 2.5, worst_day: -30, max_drawdown: -50, return_drawdown: 2, sharpe: 1.5 },
  months, years: { 2026: 100 }, equity: { dates: ["2026-01-05", "2026-02-03"], values: [40, 100] }, ...extra,
});
const DATA = {
  status: "published", published_at: "2026-12-26T20:00:00+00:00", data_through: "2026-12-21", underlyings: ["SPY", "QQQ", "XSP", "SPX"],
  strategies: [
    row("spy_straddle", "SPY short straddle", "SPY", { "2026-01": 40, "2026-02": 60 }),
    row("qqq_1w", "QQQ first-hour spread $1", "QQQ", { "2026-02": 100 }),
  ],
  groups: { All: { total: 200, months: { "2026-01": 40, "2026-02": 160 }, years: { 2026: 200 },
    best_month: { month: "2026-02", total: 160 }, worst_month: { month: "2026-01", total: 40 } } },
};

test("the Backtests tab renders", async (t) => {
  const vite = await createServer({
    root, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  try {
    const React = (await import("react")).default;
    const { renderToString } = (await import("react-dom/server")).default;
    const tab = await vite.ssrLoadModule("/src/components/BacktestsTab.jsx");
    const html = (component, props) => renderToString(React.createElement(component, props)).replaceAll("<!-- -->", "");

    await t.test("every section, the filter and the warnings", () => {
      const page = html(tab.Comparison, { data: DATA });
      for (const text of ["Scorecard", "Return/drawdown", "P&amp;L by year", "P&amp;L by month", "Equity curves", "Rules and caveats"]) assert.ok(page.includes(text), text);
      for (const u of ["All", "SPY", "QQQ", "XSP", "SPX"]) assert.ok(page.includes(`>${u}</button>`), u);
      assert.match(page, /It is not a portfolio result/);
      assert.match(page, /The per-strategy backtests under Strategies can show\s+different numbers/);
      assert.match(page, /1 unit: 1 contract, spread, fly or condor/);
      assert.doesNotMatch(page, /striped bar|Data through|Days left out|cmp-notes/, "nothing flagged, and no freshness fields in this file");
      assert.match(page, /Month total<\/th>/);
      assert.match(page, /<td class="none">—<\/td>/, "a month without trades is a dash");
      assert.match(page, /<td class="cmp-total pos">\$200<\/td><\/tr><\/tfoot>/);
      assert.match(page, /aria-sort="descending"/);
    });

    await t.test("a flagged strategy is marked and explained", () => {
      const [first, ...rest] = DATA.strategies;
      const page = html(tab.Comparison, { data: { ...DATA, strategies: [{ ...first, flag: "Leaves out costs" }, ...rest] } });
      assert.match(page, /Leaves out costs/);
      assert.match(page, /A striped bar is flagged/);
    });

    await t.test("freshness: each date, one shared note, the count of gaps and the stale banner", () => {
      const NOTE = "12-22 is missing: no opening price.";
      const [first, second] = DATA.strategies;
      const page = html(tab.Comparison, { data: { ...DATA, stale: true, expected_through: "2026-12-24", strategies: [
        { ...first, checked_through: "2026-12-24", behind: false, missing_days: ["2026-12-22"], status_note: NOTE },
        { ...second, checked_through: "2026-12-21", behind: true, missing_days: null, status_note: NOTE },
      ] } });
      assert.match(page, /<li><b>SPY short straddle and QQQ first-hour spread \$1:<\/b> 12-22 is missing: no opening price\.<\/li>/);
      assert.match(page, /<td class="txt">Dec 24, 2026<\/td>/);
      assert.match(page, /<td class="txt cmp-late">Dec 21, 2026<\/td>/);
      assert.match(page, /These results are out of date\. The last update covered Dec 24, 2026/);
      assert.match(page, /<td class="txt">1<\/td>.*<td class="txt">Unknown<\/td>/s);
    });

    await t.test("IBKR fee cards: shown when sent, absent when null or missing", () => {
      const fees = { label: "backtest, estimated IBKR fees", rates_as_of: "2026-12-26", strategies: [
        { key: "qqq_credit_spread", name: "QQQ spread", days: 40, from: "2024-02-01", to: "2026-12-24", year: 2026, cases: [
          { key: "alpaca", fee_per_day: 0.1, total: 300, this_year: 50, max_drawdown: -20 },
          { key: "ibkr_low", fee_per_day: 2, total: 200, this_year: 10, max_drawdown: -30 },
          { key: "ibkr_high", fee_per_day: 3, total: 100, this_year: -15, max_drawdown: -40 }] }] };
      const page = html(tab.Comparison, { data: { ...DATA, ibkr_fees: fees } });
      assert.match(page, /QQQ spread: Alpaca and IBKR fees/);
      assert.match(page, /Backtest, estimated IBKR fees\. One contract a day, 40 days, Feb 1, 2024 to Dec 24, 2026\./);
      assert.match(page, /2026 P&amp;L<\/th><td class="pos">\$50<\/td><td class="pos">\$10<\/td><td class="neg">−\$15<\/td>/);
      assert.match(page, /IBKR rates as of Dec 26, 2026\./);
      const partial = { ...fees, strategies: [null, { key: "xsp_iron_fly", cases: [null, { key: "ibkr_low", fee_per_day: 4, total: 90, this_year: 9, max_drawdown: -60 }] }] };
      const xsp = html(tab.Comparison, { data: { ...DATA, ibkr_fees: partial } });
      assert.match(xsp, /id="cmp-fees-xsp_iron_fly">XSP iron fly: Alpaca and IBKR fees/);
      assert.match(xsp, /Max drawdown<\/th><td>—<\/td><td>−\$60<\/td><td>—<\/td>/);
      for (const ibkr_fees of [null, undefined, { strategies: [null] }]) assert.doesNotMatch(html(tab.Comparison, { data: { ...DATA, ibkr_fees } }), /IBKR/);
    });

    await t.test("no strategy is ever called the best", () => {
      const page = html(tab.Comparison, { data: DATA });
      for (const m of page.matchAll(/best[^<]{0,40}/gi)) assert.match(m[0], /^Best month: /);
    });

    await t.test("loading, failed, not published and unreadable each say so", () => {
      const state = (props) => html(tab.ComparisonState, { data: null, error: null, onRetry() {}, ...props });
      assert.match(state({}), /Loading backtests…/);
      assert.match(state({ error: "Request failed" }), /role="alert".*Request failed.*Try again/s);
      assert.match(state({ data: { status: "not_published" } }), /Not published yet/);
      assert.match(state({ data: { status: "unreadable" } }), /can&#x27;t be read.*Publish it again/s);
    });

    await t.test("the page itself: the badge is there before any data", () => {
      assert.match(html(tab.default, {}), /Backtest, not live results/);
    });
  } finally {
    await vite.close();
  }
});
