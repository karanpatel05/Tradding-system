// Render checks for "All backtests" on Strategies: the full comparison and each state without data.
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

test("All backtests renders", async (t) => {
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
      assert.doesNotMatch(page, /under Strategies|Strategies page/, "it is on Strategies itself now");
      assert.match(page, /1 unit: 1 contract, spread, fly or condor/);
      assert.doesNotMatch(page, /striped bar|Data through|Days left out|cmp-notes/, "nothing flagged, and no freshness fields in this file");
      assert.match(page, /Month total<\/th>/);
      assert.match(page, /<td class="none">—<\/td>/, "a month without trades is a dash");
      assert.match(page, /<td class="cmp-total pos">\$200<\/td><\/tr><\/tfoot>/);
      assert.match(page, /aria-sort="descending"/);
    });

    await t.test("Backtest results by day: the latest day of every strategy first, under the app's names, then every day", () => {
      const fresh = { checked_through: "2026-02-04", missing_days: ["2026-01-06"] };
      const data = { ...DATA, strategies: [{ ...DATA.strategies[0], checked_through: "2026-02-03", missing_days: [] }, { ...DATA.strategies[1], ...fresh, equity: { dates: ["2026-01-05", "2026-02-04"], values: [40, 28.5] } }] };
      const appRows = [{ key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", ready: true, universe: ["QQQ"] }];
      const page = html(tab.Comparison, { data, appRows });
      assert.ok(page.indexOf('id="cmp-days"') < page.indexOf('id="cmp-score"'), "at the top");
      const day = page.slice(page.indexOf('id="cmp-days"'), page.indexOf('id="cmp-score"'));
      assert.match(day, /Wed, Feb 4, 2026<\/b><span>0 up, 1 down, 1 without a result<\/span><span>Latest day/);
      assert.match(day, /Backtest results by day<\/h2>.*Not your account&#x27;s results; those are in the Journal/s);
      assert.doesNotMatch(day, /P&amp;L by day|On the Strategies page/);
      assert.match(day, /Backtests of your strategies.*QQQ First-Hour Credit Spread<small>Backtest: QQQ first-hour spread \$1<\/small>.*−\$11\.50.*Other backtests.*SPY short straddle.*no result yet/s);
      const body = day.slice(day.indexOf("<tbody>"));
      assert.deepEqual([...body.matchAll(/scope="row"[^>]*>([^<]+)</g)].map((m) => m[1]), ["Wed, Feb 4, 2026", "Tue, Feb 3, 2026", "Tue, Jan 6, 2026", "Mon, Jan 5, 2026"]);
      assert.match(body, /Tue, Jan 6, 2026<\/th><td class="cmp-why">no data<\/td><td class="cmp-why">no trade<\/td>/);
      assert.doesNotMatch(day, />\$0\.00</, "a day without a result is never $0");
      assert.doesNotMatch(day, /Day total/, "no total across strategies");
      // Without the app's list, or with an older file: every backtest under its published name.
      const plain = html(tab.Comparison, { data: DATA });
      assert.match(plain, /<h3 class="cmp-h3">Backtests<\/h3>/);
      assert.match(plain, /SPY short straddle<\/span><b class="pos">\+\$60\.00/);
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
      assert.match(html(tab.default, { state: { data: null, error: null, retry() {} }, onBack() {} }), /Backtest, not your results/);
    });
  } finally {
    await vite.close();
  }
});
