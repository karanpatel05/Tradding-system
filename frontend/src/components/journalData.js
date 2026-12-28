// Journal: each day's P&L by strategy (history only). Reads the additive
// `by_strategy` field on /api/journal/calendar days[] and /api/journal/day/{d}:
// [{key, name, pnl, status: "settled"|"provisional", provisional_pnl?}], whose pnl values
// sum to the day's realized_pnl, net of fees. Older servers send no split: the
// Journal then shows day totals only.

import { unpricedCount } from "./unpriced.js";

const usd = (n) =>
  Math.abs(n).toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
// Same format as the rest of the app: "+$1,234.00" / "−$40.00" / "$0.00".
export const signedUsd = (n) =>
  n == null || !Number.isFinite(Number(n)) ? "—" : (n > 0 ? "+" : n < 0 ? "−" : "") + usd(Number(n));

// Whole dollars for the compact day-cell line: "+$1,254" / "−$40".
export const signedUsdWhole = (n) =>
  n == null || !Number.isFinite(Number(n))
    ? "—"
    : (n > 0 ? "+" : n < 0 ? "−" : "") +
      Math.abs(Number(n)).toLocaleString("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0, minimumFractionDigits: 0 });

const SHORT = { qqq_credit_spread: "QQQ", qqq_range_edge: "QQQ edge", xsp_iron_fly: "XSP", spy_iron_fly: "SPY", unattributed: "Other" };

// "QQQ", "XSP", …; otherwise the name's first word, else the key.
export function shortName(key, name) {
  if (SHORT[key]) return SHORT[key];
  const first = String(name || "").trim().split(/\s+/)[0];
  return first || String(key || "—");
}

// Whether a day's trades table must say whose each trade is: more than one strategy traded,
// or the second QQQ strategy did (its contracts look like the main spread's).
export const tellApart = (trades) => {
  const keys = new Set((trades || []).map((t) => t?.strategy_key || ""));
  return keys.size > 1 || keys.has("qqq_range_edge");
};

export const splitOf = (row) => (Array.isArray(row?.by_strategy) ? row.by_strategy : null);
export const hasSplit = (rows) => (rows || []).some((r) => splitOf(r) !== null);

// The strategies that appear in these days, for the filter: [{key, label}], by label.
export function strategiesIn(rows) {
  const seen = new Map();
  for (const r of rows || []) for (const s of splitOf(r) || []) {
    if (s?.key && !seen.has(s.key)) seen.set(s.key, shortName(s.key, s.name));
  }
  return [...seen].map(([key, label]) => ({ key, label })).sort((a, b) => a.label.localeCompare(b.label));
}

const figure = (v) => (v === null ? null : Number(v) || 0);
const unpriced = (row) => (unpricedCount(row) ? { unpriced: unpricedCount(row) } : {});

// One day's figure for the filter ("all" or a strategy key): {pnl, provisional} or
// null when there is nothing to show (no split from the server, or that strategy
// had no P&L that day). A null pnl is a day whose trades have no known price; `unpriced`
// is how many the figure leaves out, present only when there are any.
export function dayFigure(row, filter = "all") {
  if (!row) return null;
  if (filter === "all") return { pnl: figure(row.realized_pnl), provisional: row.pnl_status === "provisional", ...unpriced(row) };
  const s = (splitOf(row) || []).find((x) => x?.key === filter);
  return s ? { pnl: figure(s.pnl), provisional: s.status === "provisional", ...unpriced(s) } : null;
}

// The month's total for the filter, with whether any day in it is provisional. The total
// is null when none of its days has a known price.
export function monthTotal(rows, filter = "all") {
  let pnl = 0;
  let provisional = false;
  let days = 0;
  let known = 0;
  let left = 0;
  for (const r of rows || []) {
    const f = dayFigure(r, filter);
    if (!f) continue;
    if (f.pnl !== null) {
      pnl += f.pnl;
      known += 1;
    }
    left += f.unpriced || 0;
    provisional = provisional || f.provisional;
    days += 1;
  }
  return { pnl: days && !known ? null : Math.round(pnl * 100) / 100, provisional, days, ...(left ? { unpriced: left } : {}) };
}

// The compact per-strategy line for a day cell: [{key, label, pnl, provisional}].
export function breakdown(row) {
  return (splitOf(row) || [])
    .filter((s) => s && s.key)
    .map((s) => ({ key: s.key, label: shortName(s.key, s.name), name: s.name || shortName(s.key, s.name),
      pnl: figure(s.pnl), provisional: s.status === "provisional", ...unpriced(s),
      ...(Number.isFinite(s.fees) ? { fees: s.fees, fees_status: s.fees_status } : {}) }));
}
