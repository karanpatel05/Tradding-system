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
    return { text: `${name}: no position today`, name, figure: null, note: "no position today", title: "No position today", tone: "muted", state: "no_position" };
  }
  const p = s.pnl || null;
  // Expiring can last overnight until the booking: its figure is provisional (pnl.provisional).
  const provisional = s.state === "expiring" || p?.provisional === true;
  const suffix = provisional ? " · provisional" : s.state === "settled" ? " · settled" : "";
  if (!p || p.total == null || !Number.isFinite(p.total)) {
    return { text: `${name}: —${suffix}`, name, figure: "—", note: suffix.replace(/^ · /, ""), title: p?.reason || "P&L unavailable", tone: "muted", state: s.state };
  }
  const parts = [];
  if (Number.isFinite(p.realized)) parts.push(`Realized (after fees) ${plain(p.realized)}`);
  if (Number.isFinite(p.open)) parts.push(`Open (before closing fees) ${plain(p.open)}`);
  if (p.approximate) parts.push("≈ approximate: a leg is valued at its last mark this session");
  if (provisional) parts.push("Provisional: held to expiry, booked when the broker settles it (can be overnight)");
  return {
    text: `${name}: ${p.approximate ? "≈" : ""}${usd(p.total)}${suffix}`,
    name, figure: `${p.approximate ? "≈" : ""}${usd(p.total)}`, note: suffix.replace(/^ · /, ""),
    title: parts.join("\n"),
    tone: p.total > 0 ? "up" : p.total < 0 ? "down" : "muted",
    state: s.state,
  };
}

// How each kind of line is drawn (direction B, "risk band", picked 12-24). Strikes are
// quiet neutral hairlines that edge the band; breakeven is the one accent. None of these
// reuse the candle colours, so they never read as candles.
export const OVERLAY_COLORS = { strike: "#6e6e78", band: "rgba(180,180,188,.07)", breakeven: "#e0a43a" };
// A second strategy on the same symbol (QQQ range-edge beside the main spread) gets a hue of
// its own, for its band, lines, badge and P&L line.
const SECOND = { qqq_range_edge: { strike: "#5d8ea3", band: "rgba(111,178,204,.10)", breakeven: "#6fb2cc" } };
export const secondHue = (key) => SECOND[key] || null;
const LINE_STYLE = {
  short: { color: OVERLAY_COLORS.strike, dash: null, code: "S" },
  long: { color: OVERLAY_COLORS.strike, dash: null, code: "L" },
  body: { color: OVERLAY_COLORS.strike, dash: "2 3", code: "B" },
  wing: { color: OVERLAY_COLORS.strike, dash: null, code: "W" },
  breakeven: { color: OVERLAY_COLORS.breakeven, dash: null, code: "BE" },
};
export function lineStyle(kind) {
  return LINE_STYLE[kind] || { color: OVERLAY_COLORS.strike, dash: "4 4", code: "" };
}

// Every drawable line across the active strategies (finite prices only), with the
// strategy's entry/close times so the chart draws each line from entry to the close.
export function overlayLines(overlay) {
  return activeStrategies(overlay).flatMap((s) =>
    (s.lines || []).filter((l) => l && Number.isFinite(l.price)).map((l) => ({
      ...l, ...lineStyle(l.kind),
      ...(secondHue(s.key) ? { color: secondHue(s.key)[l.kind === "breakeven" ? "breakeven" : "strike"], strategy: shortName(s) } : {}), key: `${s.key}:${l.kind}:${l.price}`,
      start: ms(s.entry_time), end: ms(s.close_time),
    })));
}

// The risk band per strategy: from the lowest to the highest outer strike (a credit
// spread's short and long; a fly's two wings, with the body inside). Needs two distinct
// outer strikes; otherwise the lines are drawn on their own.
const OUTER = { short: true, long: true, wing: true };
export function overlayBands(overlay) {
  return activeStrategies(overlay).flatMap((s) => {
    const prices = (s.lines || []).filter((l) => l && OUTER[l.kind] && Number.isFinite(l.price)).map((l) => l.price);
    const lo = Math.min(...prices), hi = Math.max(...prices);
    if (prices.length < 2 || !(hi > lo)) return [];
    return [{ key: s.key, lo, hi, start: ms(s.entry_time), end: ms(s.close_time), ...(secondHue(s.key) ? { fill: secondHue(s.key).band } : {}) }];
  });
}

// Axis-tag text: strikes as "512 S" (whole strikes without decimals), breakeven as the
// price alone (it is the one filled tag).
export function tagText(line, fmt = (p) => p.toFixed(2)) {
  if (line.kind === "breakeven") return fmt(line.price);
  const strike = Number.isInteger(line.price) ? String(line.price) : fmt(line.price);
  return line.code ? `${strike} ${line.code}` : strike;
}

// Spread axis tags so none overlap: tags keep their order, sit at least `gap` apart and
// step around the fixed ones (the last-price tag), staying within [top, bottom] when they
// can. Returns the tags with `ty`, the drawn y (`y` is the true price position).
export function layoutTags(tags, { gap, top = -Infinity, bottom = Infinity, fixed = [] }) {
  const list = tags.map((t) => ({ ...t, ty: t.y })).sort((a, b) => a.y - b.y);
  // Step past the fixed tags, downward (dir 1) or upward (dir -1), until clear of all.
  const clear = (ty, dir = 1) => {
    for (let guard = 0; guard < fixed.length + 1; guard++) {
      const hit = fixed.find((f) => Math.abs(ty - f) < gap);
      if (hit == null) return ty;
      ty = hit + dir * gap;
    }
    return ty;
  };
  let prev = -Infinity;
  for (const t of list) { t.ty = clear(Math.max(t.ty, prev + gap, top)); prev = t.ty; }
  // Ran past the bottom: pack upward from the bottom instead, still around the fixed tags.
  if (list.length && list.at(-1).ty > bottom) {
    let next = Infinity;
    for (let i = list.length - 1; i >= 0; i--) {
      const ty = clear(Math.min(list[i].ty, next - gap, bottom), -1);
      list[i].ty = ty; next = ty;
    }
  }
  return list;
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

// The strategies with samples, for the P&L sub-pane. The first is drawn as the filled line,
// any other as a plain line in its own hue.
export const seriesStrategies = (overlay) =>
  activeStrategies(overlay).filter((s) => Array.isArray(s.series) && s.series.length);

// The pin/shares banner flag (contract field `banner`): a red badge linking to the
// existing app-wide banner. Null when there's nothing to flag.
const BANNER_TEXT = { pin: "Pin day", shares: "Shares open" };
export function bannerBadge(s) {
  const kind = s?.banner;
  if (!kind) return null;
  return { kind, text: BANNER_TEXT[kind] || String(kind), title: "Open the notice at the top of the page" };
}
