// Pure helpers for the XSP full-backtest overview (report kind "full-backtest").
// Inputs are the report's pass-through summary keys: headline, per_year_by_spread,
// matrix, equity_curve_5k, per_fly_cumulative, stop_hours.

const monthYear = new Intl.DateTimeFormat("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
const isoMonthYear = (iso) => monthYear.format(new Date(iso + "T12:00:00Z"));

// The facts behind the verdict banner: one fly's result and what a $5,000 account did.
export function verdictFacts(report) {
  const h = report.headline || {};
  // The compounding $5,000 account; `performance` is the fixed-equity, one-fly basis.
  const eq = report.account_5k || h.equity_5k || {};
  const curve = report.equity_curve_5k || [];
  const low = curve.reduce((min, row) => (min == null || row.equity < min.equity ? row : min), null);
  return {
    totalPnl: h.total_pnl ?? null,
    traded: h.traded ?? null,
    sessions: h.sessions ?? null,
    width: h.width ?? null,
    gapShare: h.data_gap_share ?? (h.sessions ? (h.data_gap_skips ?? 0) / h.sessions : null),
    gaps: h.data_gap_skips ?? null,
    accountStart: eq.start ?? null,
    accountEnd: eq.end ?? null,
    accountLow: eq.min_equity ?? low?.equity ?? null,
    accountLowWhen: eq.min_equity_date ? isoMonthYear(eq.min_equity_date) : low ? isoMonthYear(low.date) : null,
    sitOutDays: eq.equity_skipped_days ?? null,
    returnPct: eq.return_pct ?? null,
    accountMaxDrawdownPct: eq.max_drawdown_pct ?? null,
    flyMaxDrawdown: report.summary?.max_drawdown ?? h.max_drawdown ?? null,
  };
}

const spreadKey = (w) => Number(w).toFixed(2);

// Rows for a grouped bar chart: one row per year, one value per modeled spread.
export function yearBySpread(perYearBySpread = {}) {
  const spreads = Object.keys(perYearBySpread).sort((a, b) => Number(a) - Number(b));
  const years = [...new Set(spreads.flatMap((s) => Object.keys(perYearBySpread[s] || {})))].sort();
  const rows = years.map((year) => {
    const row = { year };
    for (const s of spreads) row[s] = perYearBySpread[s]?.[year]?.pnl ?? null;
    return row;
  });
  return { spreads, rows };
}

// The sensitivity matrix as a pivot: rows = test label, columns = spread, for one fee.
export function matrixPivot(matrix = [], fee) {
  const fees = [...new Set(matrix.map((m) => m.fee_per_contract))].sort((a, b) => a - b);
  const useFee = fee ?? matrix.find((m) => m.headline)?.fee_per_contract ?? fees[0];
  const spreads = [...new Set(matrix.map((m) => spreadKey(m.width)))].sort((a, b) => Number(a) - Number(b));
  const labels = [];
  for (const m of matrix) if (!labels.includes(m.label)) labels.push(m.label);
  const cell = (label, spread) =>
    matrix.find((m) => m.label === label && spreadKey(m.width) === spread && m.fee_per_contract === useFee) || null;
  return {
    fees, fee: useFee, spreads,
    rows: labels.map((label) => ({ label, cells: spreads.map((s) => cell(label, s)) })),
  };
}

// Cumulative curves for the chart: one fly, or the $5,000 account with its sit-out days.
export function curveRows(report, mode) {
  if (mode === "account") {
    const start = report.account_5k?.start ?? report.headline?.equity_5k?.start ?? 5000;
    return {
      initialEquity: start,
      rows: (report.equity_curve_5k || []).map((r) => ({ date: r.date, traded: !r.skipped, cumulative: r.equity - start })),
    };
  }
  return {
    initialEquity: null,
    rows: (report.per_fly_cumulative || []).map((r) => ({ date: r.date, traded: true, cumulative: r.cum })),
  };
}

// Stop counts by time-of-day bucket for both shorts, plus the largest count for bar widths.
export function stopsByHour(stopHours = {}) {
  const call = stopHours.short_call || {};
  const put = stopHours.short_put || {};
  const buckets = [...new Set([...Object.keys(call), ...Object.keys(put)])].sort();
  const rows = buckets.map((bucket) => ({ bucket, call: call[bucket] ?? 0, put: put[bucket] ?? 0 }));
  const max = Math.max(1, ...rows.flatMap((r) => [r.call, r.put]));
  return { rows, max };
}
