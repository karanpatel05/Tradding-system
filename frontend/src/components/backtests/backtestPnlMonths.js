// The report's dates are exchange-session ISO dates. Keep them as strings so
// grouping and ordering are independent of the browser's time zone.
export function backtestPnlMonths(report) {
  const byDate = new Map();
  for (const status of ["missing", "skipped"]) {
    for (const date of report[status + "_dates"] ?? []) {
      byDate.set(date, { date, status, pnl: null });
    }
  }
  for (const { date, pnl } of report.sessions) {
    byDate.set(date, { date, status: "traded", pnl });
  }
  for (const date of report.unresolved_dates ?? []) {
    byDate.set(date, { date, status: "unresolved", pnl: null });
  }

  const byMonth = new Map();
  const oldestFirst = [...byDate.values()].sort((a, b) => a.date.localeCompare(b.date));
  for (const day of oldestFirst) {
    if (day.date < report.start || day.date > report.end) continue;
    const month = day.date.slice(0, 7);
    if (!byMonth.has(month)) byMonth.set(month, []);
    byMonth.get(month).push(day);
  }

  const initialEquity = report.performance?.initial_equity;
  let equityMicros = Number.isFinite(initialEquity) ? Math.round(initialEquity * 1e6) : null;
  const months = [];
  for (const [month, days] of byMonth) {
    const traded = days.filter((day) => day.status === "traded");
    const trades = traded.length;
    const wins = traded.filter((day) => day.pnl > 0).length;
    const unresolved = days.some((day) => day.status === "unresolved");
    // Carry the opening balance forward at the daily export's six-decimal precision.
    const micros = unresolved ? null : traded.reduce((sum, day) => sum + Math.round(day.pnl * 1e6), 0);
    months.push({
      month, days: days.reverse(), trades, wins,
      winRatePct: trades ? 100 * wins / trades : null,
      netPnl: micros === null ? null : micros / 1e6,
      returnPct: equityMicros > 0 && micros !== null ? 100 * micros / equityMicros : null,
    });
    equityMicros = equityMicros === null || micros === null ? null : equityMicros + micros;
  }
  return months.reverse();
}

export function backtestPnlYears(report, months = backtestPnlMonths(report)) {
  const years = new Map();
  const firstYear = Number(report.start.slice(0, 4));
  const lastYear = Number(report.end.slice(0, 4));
  for (let year = lastYear; year >= firstYear; year--) {
    years.set(year, { year, trades: 0, micros: 0 });
  }
  for (const { month, netPnl, trades } of months) {
    const totals = years.get(Number(month.slice(0, 4)));
    totals.trades += trades;
    totals.micros = netPnl === null || totals.micros === null
      ? null
      : totals.micros + Math.round(netPnl * 1e6);
  }
  return Array.from(years.values(), ({ year, trades, micros }) => ({
    year, trades, netPnl: micros === null ? null : micros / 1e6,
  }));
}
