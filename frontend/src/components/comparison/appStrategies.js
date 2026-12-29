// Which backtests belong to the strategies on the Strategies page: same rules, same width.
// Their names there come from the app itself, so a strategy reads the same on both pages.
// A new strategy with a backtest needs a line here; until then it is listed without one.
const BACKTEST_OF = { qqq_credit_spread: "qqq_1w", qqq_range_edge: "qqq_re_1w", xsp_iron_fly: "xsp_ironfly" };
// Where the app does something the backtest doesn't.
const DIFFERS = { qqq_range_edge: "On some days the app sells further out." };

// {app, others} for the daily view. `appRows`: the strategies list ([] or null while unread:
// then every backtest keeps its published name and none is claimed to be in the app).
export function splitByApp(strategies, appRows, underlying = "All") {
  const real = (appRows || []).filter((a) => a?.key && a.ready && !a.archived
    && (underlying === "All" || (a.universe || []).includes(underlying)));
  const app = real.map((a) => {
    const s = strategies.find((x) => x.strategy === BACKTEST_OF[a.key]);
    return s ? { ...s, label: a.name, backtest: s.name, differs: DIFFERS[a.key] || null } : { strategy: a.key, label: a.name, none: true };
  });
  const taken = new Set(app.map((s) => s.strategy));
  return { app, others: strategies.filter((s) => !taken.has(s.strategy)).map((s) => ({ ...s, label: s.name, backtest: null })) };
}
