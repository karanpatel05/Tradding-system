// One day at a time, from what the comparison already sends: the running total per traded day
// (`equity`), the days without market data and how far each strategy has been tested. A day
// without a result always says why; it is never $0.
const cents = (v) => Math.round(v * 100) / 100 + 0; // + 0: never −0

export const NO_DATA = "no data", NO_TRADE = "no trade", NOT_YET = "no result yet", BEFORE = "not started", UNKNOWN = "no result", NO_BACKTEST = "no backtest";

export function dailyResults(strategy) {
  const { dates = [], values = [] } = strategy?.equity || {};
  return new Map(dates.map((d, i) => [d, cents(values[i] - (i ? values[i - 1] : 0))]));
}

// {pnl} or {why}: `daily` is dailyResults(strategy).
export function dayState(strategy, daily, date) {
  if (strategy.none) return { why: NO_BACKTEST };
  if (daily.has(date)) return { pnl: daily.get(date) };
  const first = strategy.equity?.dates?.[0];
  if (!first || date < first) return { why: BEFORE };
  if (strategy.missing_days?.includes(date)) return { why: NO_DATA };
  if (!strategy.checked_through) return { why: UNKNOWN };
  // Maybe tried already: its prices were missing, or its updates are paused (status_note says).
  if (date > strategy.checked_through) return { why: NOT_YET };
  // Its records can't tell a gap from a day without a trade.
  return { why: Array.isArray(strategy.missing_days) ? NO_TRADE : UNKNOWN };
}

// Every day on which a strategy has a result or a gap, newest first.
export function allDays(strategies) {
  const days = new Set();
  for (const s of strategies) for (const d of [...(s.equity?.dates || []), ...(s.missing_days || [])]) days.add(d);
  return [...days].sort().reverse();
}

export function dayCounts(states) {
  const n = (f) => states.filter(f).length;
  return { up: n((s) => s.pnl > 0), down: n((s) => s.pnl < 0), flat: n((s) => s.pnl === 0), none: n((s) => s.why) };
}
