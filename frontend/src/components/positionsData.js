// Pure helpers for Positions (today only): broker stops per leg, account totals for
// today, and today's orders.
import { closedOutside } from "./closedOutside.js";
import { unpricedCount } from "./unpriced.js";

// Today's date in New York as YYYY-MM-DD.
export function nyDate(now = new Date()) {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" })
    .formatToParts(now).map((x) => [x.type, x.value]));
  return `${p.year}-${p.month}-${p.day}`;
}

// A broker stop's status in plain words, and whether it needs attention (warn).
// "unresolved" means the app sent it but doesn't know its state yet: NOT protecting
// the leg as far as we know, so "unconfirmed" in warning style. Unknown → warn too.
export function stopState(status) {
  const s = String(status || "").toLowerCase();
  if (["working", "new", "accepted", "pending_new", "held"].includes(s)) return { text: "working", warn: false };
  if (s === "unresolved") return { text: "unconfirmed", warn: true };
  if (s === "partially_filled") return { text: "triggered (part)", warn: true };
  if (s === "filled") return { text: "triggered", warn: false };
  if (["canceled", "cancelled", "expired"].includes(s)) return { text: "cancelled", warn: true };
  if (s === "rejected") return { text: "rejected", warn: true };
  return { text: s || "unknown", warn: true };
}
export const stopStatus = (status) => stopState(status).text;

const price = (v) => (Number.isFinite(v) ? `$${v.toFixed(2)}` : null);

// { [leg symbol]: "stop $14.10 · working" } from a strategy's /sessions payload, for
// today's session only. Legs without a broker stop are absent.
export function stopsBySymbol(sessionsPayload, today = nyDate()) {
  const rows = Array.isArray(sessionsPayload?.sessions) ? sessionsPayload.sessions
    : Array.isArray(sessionsPayload) ? sessionsPayload : [];
  const row = rows.find((r) => (r?.session_date || r?.date) === today);
  const out = {};
  for (const leg of row?.legs || []) {
    const bs = leg?.broker_stop;
    if (!bs || !leg.symbol) continue;
    const at = price(bs.stop_price);
    const st = stopState(bs.status);
    out[String(leg.symbol).replace(/\s+/g, "")] = { text: `${at ? `stop ${at} · ` : ""}${st.text}`, warn: st.warn };
  }
  return out;
}

// Account totals for today from the live-positions rows: realized, open, and their sum.
// Null figures when no row has the number.
export function todayTotals(rows) {
  const list = Object.values(rows || {}).filter(Boolean);
  const sum = (k, from = list) => {
    const vals = from.map((r) => r[k]).filter(Number.isFinite);
    return vals.length ? Math.round(vals.reduce((a, b) => a + b, 0) * 100) / 100 : null;
  };
  const realized = sum("realized_pnl");
  const open = sum("unrealized_pnl");
  // Partly closed at Alpaca with no result yet: the leg that is left isn't that trade's P&L.
  const counted = sum("unrealized_pnl", list.filter((r) => closedOutside(r) !== "waiting"));
  const total = realized == null && counted == null ? null : Math.round(((realized || 0) + (counted || 0)) * 100) / 100;
  return { realized, open, total };
}

// How many of these strategies have no complete figure: the totals leave them out, so the
// page says "partial" instead of showing a smaller number as the whole.
export function missingFigures(rows, keys) {
  // A realized figure missing only because a price is unknown has its own note. So has a trade
  // partly closed at Alpaca, also when the leg that is left has no price.
  return (keys || []).filter((k) => {
    const r = rows?.[k];
    if (closedOutside(r) === "waiting" && unpricedCount(r)) return false;
    return (!Number.isFinite(r?.realized_pnl) && !unpricedCount(r)) || !Number.isFinite(r?.unrealized_pnl);
  }).length;
}
// The same for the open figure alone, which has no such note: every row without one counts.
export const missingOpen = (rows, keys) => (keys || []).filter((k) => !Number.isFinite(rows?.[k]?.unrealized_pnl)).length;

// The Positions page shows the app's own records, so it stays filled (or empty) when
// Alpaca can't be read. This is the warning for that, or null. Two reads are watched: the
// positions one and today's orders, because either can fail alone. A read that worked can
// still carry a note: a position left out because the records and the account differ.
export function brokerWarning(positions, note, orders) {
  if (positions !== null && orders !== "error") return positions && note ? note : null;
  const why = positions === null && note ? ` (${String(note).replace(/\.+$/, "")})` : "";
  return `Alpaca can't be read right now${why}. Positions here come from the app's own records and may not match the account, so check Alpaca.${positions && note ? ` ${note}` : ""}`;
}

// Today's orders (GET /api/orders/today → {date, orders: [...]}), newest first, with an
// ET time; a bare list is accepted too.
export function orderRows(payload) {
  const list = Array.isArray(payload) ? payload : payload?.orders;
  if (!Array.isArray(list)) return [];
  return [...list]
    .sort((a, b) => String(b.at).localeCompare(String(a.at)))
    .map((o) => ({
      ...o,
      time: o.at ? new Date(o.at).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) : "—",
      priceText: price(o.price) ? `${price(o.price)}${o.price_kind && o.price_kind !== "fill" ? ` ${o.price_kind}` : ""}` : "—",
      qtyText: Number.isFinite(o.filled_qty) && Number.isFinite(o.qty) && o.filled_qty !== o.qty && o.filled_qty > 0 ? `${o.filled_qty} of ${o.qty}` : (o.qty ?? "—"),
    }));
}
