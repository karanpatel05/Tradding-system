// Strategy P&L on the Chart (ADR-0028): pure helpers for the overlay returned by
// GET /api/chart/strategy-overlay?symbol=. The chart never computes P&L itself: every
// figure comes from the server (the same live_positions as Positions).

const usd = (n) => (n < 0 ? "−$" : "+$") + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const plain = (n) => (n < 0 ? "−$" : "$") + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

// Strategies that have something to draw today (not no_position).
export const activeStrategies = (overlay) =>
  (overlay?.strategies || []).filter((s) => s && s.state && s.state !== "no_position");

// "XSP iron fly" from "XSP 0DTE Iron Fly"-style names, for the badge.
export function shortName(s) {
  const name = String(s?.name || s?.key || "Strategy");
  return name.replace(/\b0DTE\s+/i, "").replace(/\bFirst-Hour\s+/i, "").replace(/\s+/g, " ").trim();
}

// The header badge for one strategy: {text, title, tone, state}.
export function badgeModel(s) {
  const name = shortName(s);
  if (!s || s.state === "no_position") {
    return { text: `${name}: no position today`, title: "No position today", tone: "muted", state: "no_position" };
  }
  const p = s.pnl || null;
  // Expiring can last overnight until the booking: its figure is provisional (pnl.provisional).
  const provisional = s.state === "expiring" || p?.provisional === true;
  const suffix = provisional ? " · provisional" : s.state === "settled" ? " · settled" : "";
  if (!p || p.total == null || !Number.isFinite(p.total)) {
    return { text: `${name}: —${suffix}`, title: p?.reason || "P&L unavailable", tone: "muted", state: s.state };
  }
  const parts = [];
  if (Number.isFinite(p.realized)) parts.push(`Realized (after fees) ${plain(p.realized)}`);
  if (Number.isFinite(p.open)) parts.push(`Open (before closing fees) ${plain(p.open)}`);
  if (p.approximate) parts.push("≈ approximate: a leg is valued at its last mark this session");
  if (provisional) parts.push("Provisional: held to expiry, booked when the broker settles it (can be overnight)");
  return {
    text: `${name}: ${p.approximate ? "≈" : ""}${usd(p.total)}${suffix}`,
    title: parts.join("\n"),
    tone: p.total > 0 ? "up" : p.total < 0 ? "down" : "muted",
    state: s.state,
  };
}

// How each kind of line is drawn.
const LINE_STYLE = {
  short: { color: "#f47a7a", dash: "6 4" },
  body: { color: "#f47a7a", dash: "6 4" },
  long: { color: "#4ade9a", dash: "6 4" },
  wing: { color: "#4ade9a", dash: "6 4" },
  breakeven: { color: "#f5b84a", dash: "2 4" },
};
export function lineStyle(kind) {
  return LINE_STYLE[kind] || { color: "#9aa7b6", dash: "4 4" };
}

// Every drawable line across the active strategies (finite prices only).
export function overlayLines(overlay) {
  return activeStrategies(overlay).flatMap((s) =>
    (s.lines || []).filter((l) => l && Number.isFinite(l.price)).map((l) => ({ ...l, ...lineStyle(l.kind), key: `${s.key}:${l.kind}:${l.price}` })));
}

const ms = (iso) => {
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
};

// The entry times (ms) to mark on the chart.
export const entryTimes = (overlay) =>
  activeStrategies(overlay).map((s) => ms(s.entry_time)).filter((t) => t != null);

// Today's P&L aligned to the bars: for each bar, the latest sample before the bar's
// end; null before the first sample or after the session (no extrapolation).
export function pnlByBar(series, bars, barMs) {
  const pts = (series || []).map((p) => ({ t: ms(p?.t), v: p?.total }))
    .filter((p) => p.t != null && Number.isFinite(p.v)).sort((a, b) => a.t - b.t);
  if (!pts.length) return bars.map(() => null);
  const first = pts[0].t, last = pts.at(-1).t;
  let j = -1;
  return bars.map((b) => {
    const end = b.time + (barMs || 0);
    // A bar covers [time, time + barMs): a sample stamped at its end belongs to the next bar.
    while (j + 1 < pts.length && pts[j + 1].t < end) j++;
    if (j < 0 || end <= first || b.time > last) return null;
    return pts[j].v;
  });
}

// The strategy whose series feeds the P&L sub-pane: the first active one with samples.
export const seriesStrategy = (overlay) =>
  activeStrategies(overlay).find((s) => Array.isArray(s.series) && s.series.length) || null;

// The pin/shares banner flag (contract field `banner`): a red badge linking to the
// existing app-wide banner. Null when there's nothing to flag.
const BANNER_TEXT = { pin: "Pin day", shares: "Shares open" };
export function bannerBadge(s) {
  const kind = s?.banner;
  if (!kind) return null;
  return { kind, text: BANNER_TEXT[kind] || String(kind), title: "Open the notice at the top of the page" };
}
