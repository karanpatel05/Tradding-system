// Pure helpers for Positions (today only): broker stops per leg, account totals for
// today, and today's orders.

// Today's date in New York as YYYY-MM-DD.
export function nyDate(now = new Date()) {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" })
    .formatToParts(now).map((x) => [x.type, x.value]));
  return `${p.year}-${p.month}-${p.day}`;
}

// A broker stop's status in plain words (BACKEND's mapping): working / triggered /
// cancelled / rejected; anything unknown is shown as the raw status.
export function stopStatus(status) {
  const s = String(status || "").toLowerCase();
  if (["working", "unresolved", "new", "accepted", "pending_new", "held", "partially_filled"].includes(s)) return "working";
  if (s === "filled") return "triggered";
  if (["canceled", "cancelled", "expired"].includes(s)) return "cancelled";
  if (s === "rejected") return "rejected";
  return s || "unknown";
}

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
    out[String(leg.symbol).replace(/\s+/g, "")] = `${at ? `stop ${at} · ` : ""}${stopStatus(bs.status)}`;
  }
  return out;
}

// Account totals for today from the live-positions rows: realized, open, and their sum.
// Null figures when no row has the number.
export function todayTotals(rows) {
  const list = Object.values(rows || {}).filter(Boolean);
  const sum = (k) => {
    const vals = list.map((r) => r[k]).filter(Number.isFinite);
    return vals.length ? Math.round(vals.reduce((a, b) => a + b, 0) * 100) / 100 : null;
  };
  const realized = sum("realized_pnl");
  const open = sum("unrealized_pnl");
  const total = realized == null && open == null ? null : Math.round(((realized || 0) + (open || 0)) * 100) / 100;
  return { realized, open, total };
}

// Today's orders (GET /api/orders/today), newest first, with an ET time.
export function orderRows(list) {
  if (!Array.isArray(list)) return [];
  return [...list]
    .sort((a, b) => String(b.at).localeCompare(String(a.at)))
    .map((o) => ({
      ...o,
      time: o.at ? new Date(o.at).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) : "—",
      priceText: price(o.price) ?? "—",
    }));
}
