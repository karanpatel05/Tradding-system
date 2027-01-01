// One backtest by year, month and day, and the options of a day. Totals come from the
// published figures; only single days are worked out here. Pure.
import { BEFORE, allDays, dailyResults, dayState } from "../comparison/daily.js";

const count = (days) => ({ up: days.filter((d) => d.pnl > 0).length, down: days.filter((d) => d.pnl < 0).length });

// [{year, total, up, down, months: [{month, total, up, down, days: [{date, pnl} | {date, why}]}]}],
// newest first. `all`: every backtest, whose days together are the trading days.
export function backtestTree(strategy, all) {
  const daily = dailyResults(strategy);
  const days = allDays(all?.length ? all : [strategy]).map((date) => ({ date, ...dayState(strategy, daily, date) })).filter((d) => d.why !== BEFORE);
  const group = (list, size) => {
    const out = new Map();
    for (const d of list) out.set(d.date.slice(0, size), [...(out.get(d.date.slice(0, size)) || []), d]);
    return [...out];
  };
  return group(days, 4).map(([year, inYear]) => ({
    year, total: strategy.years?.[year] ?? null, ...count(inYear),
    months: group(inYear, 7).map(([month, list]) => ({ month, total: strategy.months?.[month] ?? null, ...count(list), days: list })),
  }));
}

// The backtests whose days have their options saved, and in which form.
// QQQ has two saved series; the published result holds to expiry, like the app.
const SAVED = { xsp_ironfly: { id: "full-backtest", form: "fly" }, qqq_1w: { id: "first-hour-hold-to-expiry", form: "spread" } };
export const savedForm = (backtest) => SAVED[backtest] ?? null;
export const savedReport = (backtest, reports) => (reports || []).find((r) => r.id === SAVED[backtest]?.id) ?? null;

const same = (a, b) => typeof a === "number" && Math.abs(a - b) < 0.011;

// Whether a saved trade is the one behind the day's result. QQQ's options were saved with
// other prices than the result, so on some days they'd tell another story: then they aren't shown.
export function fits(form, trade, pnl) {
  if (!trade || (trade.status && trade.status !== "traded")) return false;
  if (form === "fly") return Boolean(trade.legs?.length) && same(trade.net_pnl / (trade.contracts || 1), pnl);
  return same(trade.gross_pnl, pnl);
}

export const WHY = {
  "no data": "Prices were missing for this day, so it has no result.",
  "no trade": "This backtest didn't trade on this day.",
  "no result yet": "This day hasn't been tested yet.",
  "no result": "There is no result for this day, and the records don't say why.",
};
export const ONLY_RESULT = "For this backtest only the result of the day is saved so far, not its options.";
export const OTHER_PRICES = "The options of this day aren't saved with the prices of this result, so they aren't shown.";
