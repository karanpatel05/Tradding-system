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
  const newestFirst = [...byDate.values()].sort((a, b) => b.date.localeCompare(a.date));
  for (const day of newestFirst) {
    if (day.date < report.start || day.date > report.end) continue;
    const month = day.date.slice(0, 7);
    if (!byMonth.has(month)) byMonth.set(month, []);
    byMonth.get(month).push(day);
  }

  return Array.from(byMonth, ([month, days]) => {
    const traded = days.filter((day) => day.status === "traded");
    const unresolved = days.some((day) => day.status === "unresolved");
    // SPY exports six decimal places. Preserve them through the monthly sum.
    const micros = traded.reduce((sum, day) => sum + Math.round(day.pnl * 1e6), 0);
    return { month, days, trades: traded.length, netPnl: unresolved ? null : micros / 1e6 };
  });
}

export function backtestPnlYears(report) {
  const years = new Map();
  const firstYear = Number(report.start.slice(0, 4));
  const lastYear = Number(report.end.slice(0, 4));
  for (let year = lastYear; year >= firstYear; year--) {
    years.set(year, { year, trades: 0, micros: 0 });
  }
  for (const { month, netPnl, trades } of backtestPnlMonths(report)) {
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
