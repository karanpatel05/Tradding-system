// "Your account" on the Strategies page: the live strategies' results per day, from the same
// answer as the Journal (/api/journal/calendar). A day or period without a known result is
// never $0. Pure.
import { splitOf } from "../journalData.js";
import { isQqqSpread } from "../rangeEdge.js";
import { unpricedCount } from "../unpriced.js";

const cents = (v) => Math.round(v * 100) / 100 + 0; // + 0: never −0
const known = (v) => typeof v === "number" && Number.isFinite(v);

export const NO_TRADE = "no trade", OPEN = "open", NOT_KNOWN = "not known", UNCLEAR = "—";

export const nyToday = (now = new Date()) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(now);

// What the strategies list says about a strategy's trade: "open", "pending" (past the close, its
// result isn't booked), "unknown" (it couldn't be read) or null.
export function tradeState(s) {
  const h = s?.holdings;
  if (!h) return null;
  if (h.open_legs > 0) return "open";
  if (h.pending_settlement) return "pending";
  return h.available === false || h.open_legs == null ? "unknown" : null;
}

const nyHour = (now) => Number(new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "2-digit", hourCycle: "h23" }).format(now));

// "2027-01-05 before" / "… after" 10 a.m. in New York.
export const morningOf = (now = new Date()) => `${nyToday(now)} ${nyHour(now) < 10 ? "before" : "after"}`;

// Those states by strategy; null while the list isn't read. Before 1 p.m., the earliest close,
// "pending" is about the day before, not today.
export function holdingNow(strategies, now = new Date()) {
  if (!strategies) return null;
  const today = nyHour(now) >= 13;
  return new Map(strategies.map((s) => [s.key, tradeState(s)]).filter(([, state]) => state && (state !== "pending" || today)));
}
const held = (state) => state === "open" || state === "pending";

// Open legs that no strategy's own row explains. A QQQ trade held to expiry, or closed at
// Alpaca and not booked, keeps its two legs open in the records although its row is there.
function heldLegs(row, rows) {
  const explained = rows.filter((s) => isQqqSpread(s.key) && (s.status === "provisional" || unpricedCount(s) > 0)).length;
  return (row.open_count || 0) - 2 * explained;
}

// One day: {date, pnl, provisional, unpriced, open}. `pnl` is null when nothing of it is known:
// the server sends 0 for a day with only an open trade.
export function dayOf(row) {
  const rows = splitOf(row);
  const provisional = row.pnl_status === "provisional";
  const has = rows ? rows.some((s) => known(s.pnl)) : provisional || row.closed_count > 0;
  return {
    date: row.date, row, provisional,
    pnl: has && known(row.realized_pnl) ? row.realized_pnl : null,
    unpriced: unpricedCount(row),
    open: rows ? heldLegs(row, rows) > 0 : row.open_count > 0 && !provisional,
  };
}

// The calendar's days, newest first; days without any trade aren't in its answer.
export const daysOf = (answer) => (answer?.days || []).filter((r) => r?.date).map(dayOf).sort((a, b) => (a.date < b.date ? 1 : -1));

// The first day of the month before: late bookings and real fees change only recent days.
export function recentFrom(today) {
  const [y, m] = today.split("-").map(Number);
  return m === 1 ? `${y - 1}-12-01` : `${y}-${String(m - 1).padStart(2, "0")}-01`;
}

const FROM = "2020-01-01"; // every day there is: the answer only holds days with trades
const KEEP_MS = 60 * 60_000;

// Reads the calendar: all of it the first time, on Refresh and after an hour, else only the
// recent part, put over what is there. A year of days costs the server a second or two.
export function calendarReader(fetchDays, now = () => Date.now()) {
  let kept = null; // { rows, at, reload }
  return async (today, reload = 0) => {
    const whole = !kept || kept.reload !== reload || now() - kept.at > KEEP_MS;
    const from = whole ? FROM : recentFrom(today);
    const rows = (await fetchDays(from, today))?.days || [];
    kept = whole || !kept ? { rows, at: now(), reload } : { ...kept, rows: [...kept.rows.filter((r) => r.date < from), ...rows] };
    return daysOf({ days: kept.rows });
  };
}

// Today's day with what the strategies list knows: the calendar's count alone can miss an open
// trade behind another one that closed without a price.
export const withHolding = (days, today, holding) => days.map((d) => {
  if (d.date !== today || !holding) return d;
  const rows = splitOf(d.row) || [];
  const unsure = [...holding].some(([key, state]) => state === "unknown" && !rows.some((s) => s.key === key));
  return { ...d, unsure, open: d.open || [...holding].some(([key, state]) => held(state) && !rows.some((s) => s.key === key && (s.status === "provisional" || unpricedCount(s) > 0))) };
});

// A known part with the rest still open. Later than its day a trade is open only as delivered
// shares: one record, where a trade has two or four. They belong to a QQQ spread of that day.
function partOpen(day, key, state) {
  if (held(state)) return { open: true };
  const rows = splitOf(day.row);
  if (!isQqqSpread(key) || state || heldLegs(day.row, rows) % 2 !== 1) return {};
  return { open: rows.filter((s) => isQqqSpread(s.key) && known(s.pnl) && s.status !== "provisional").length === 1 ? true : "maybe" };
}

// What one strategy shows for a day: {pnl, provisional, unpriced} or {why}. The calendar doesn't
// say whose an open trade is; for today the strategies list does (`holding`).
export function cellOf(day, key, { today, holding } = {}) {
  const s = (splitOf(day.row) || []).find((x) => x?.key === key);
  const state = day.date === today ? holding?.get(key) : null;
  // A part closed, the rest still open: that is only a part of the day's result.
  if (s) return known(s.pnl) ? { pnl: s.pnl, provisional: s.status === "provisional", unpriced: unpricedCount(s), ...(s.status === "provisional" ? {} : partOpen(day, key, state)) } : { why: NOT_KNOWN };
  if (held(state)) return { why: OPEN };
  if (state === "unknown") return { why: NOT_KNOWN };
  if (!splitOf(day.row)) return { why: UNCLEAR };
  if (!day.open) return { why: NO_TRADE };
  if (day.date === today && holding) return { why: NO_TRADE };
  return { why: UNCLEAR };
}

// What no column of the table names, so the columns always add up to the day's total.
export function otherOf(day, keys) {
  const rest = (splitOf(day.row) || []).filter((s) => !keys.includes(s?.key));
  if (!rest.length) return null;
  const priced = rest.filter((s) => known(s.pnl));
  return priced.length
    ? { pnl: cents(priced.reduce((n, s) => n + s.pnl, 0)), provisional: priced.some((s) => s.status === "provisional"), unpriced: rest.reduce((n, s) => n + unpricedCount(s), 0) }
    : { why: NOT_KNOWN };
}

// A period: the known days added up like the Journal's month, and what is left out.
export function periodOf(days) {
  const priced = days.filter((d) => d.pnl !== null);
  return {
    pnl: priced.length ? cents(priced.reduce((n, d) => n + d.pnl, 0)) : null,
    provisional: priced.filter((d) => d.provisional).length,
    unpriced: days.reduce((n, d) => n + d.unpriced, 0),
    open: days.some((d) => d.open),
    unsure: days.some((d) => d.unsure),
    days: days.length,
  };
}

// The words under a figure, or null. A provisional result (the Journal's word) can still change
// the next morning: a day says so, a period says how many of its days are. `none`: what to say when there was no trade at all.
export function noteOf(p, none = "no trades") {
  const left = [p.unpriced > 0 && `${p.unpriced} unknown trade${p.unpriced === 1 ? "" : "s"}`, p.open && "what is still open",
    p.unsure && "what the app can't tell yet"].filter(Boolean);
  if (p.pnl === null) return p.open ? (p.unpriced ? `a trade is open, ${p.unpriced} not known` : "a trade is still open") : p.unpriced ? "result not known yet" : p.unsure ? "the app can't tell yet if there is a trade" : none;
  return [p.provisional === true ? "provisional" : p.provisional > 0 && `${p.provisional} day${p.provisional === 1 ? "" : "s"} provisional`, left.length && `without ${left.join(" and ")}`].filter(Boolean).join(", ") || null;
}

// The three figures at the top. Today's day is there as soon as a trade was opened.
export function figuresOf(days, today, holding = null) {
  const one = days.filter((d) => d.date === today);
  // The list may know of an open trade before the calendar was read again.
  const now = periodOf(one);
  const states = one.length ? [] : [...(holding?.values() || [])];
  // While an entry runs the server can't say what is held: then it isn't "no trade yet" either.
  const unsure = states.includes("unknown");
  const withToday = (p) => ({ ...p, unsure: p.unsure || unsure });
  return {
    today: { ...now, provisional: now.provisional > 0, open: now.open || states.includes("open"), unsure: now.unsure || unsure },
    month: withToday(periodOf(days.filter((d) => d.date.slice(0, 7) === today.slice(0, 7)))),
    all: withToday(periodOf(days)),
    since: days.at(-1)?.date ?? null,
  };
}
