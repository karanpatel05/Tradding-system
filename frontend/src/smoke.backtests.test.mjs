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
    row("spy_ironfly", "SPY iron fly $10", "SPY", { "2026-01": 40, "2026-02": 60 }, { flag: "Gross of half-spread" }),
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

    await t.test("every section, the filter, the flag and the warnings", () => {
      const page = html(tab.Comparison, { data: DATA });
      for (const text of ["Scorecard", "Return/drawdown", "P&amp;L by year", "P&amp;L by month", "Equity curves", "Rules and caveats"]) assert.ok(page.includes(text), text);
      for (const u of ["All", "SPY", "QQQ", "XSP", "SPX"]) assert.ok(page.includes(`>${u}</button>`), u);
      assert.match(page, /It is not a portfolio result/);
      assert.match(page, /The per-strategy backtests under Strategies can show\s+different numbers/);
      assert.match(page, /Gross of half-spread/);
      assert.match(page, /Month total<\/th>/);
      assert.match(page, /<td class="none">—<\/td>/, "a month without trades is a dash");
      assert.match(page, /<td class="cmp-total pos">\$200<\/td><\/tr><\/tfoot>/);
      assert.match(page, /aria-sort="descending"/);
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
