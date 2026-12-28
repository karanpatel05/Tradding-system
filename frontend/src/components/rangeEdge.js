// The QQQ range-edge spread beside the main QQQ spread (ADR-0032): the words for what the
// two share. Pure. A number the server doesn't know is null and reads as unknown, never 0.
import { usd } from "./money.js";

export const RANGE_EDGE_KEY = "qqq_range_edge";
export const BOTH_KEY = "qqq_both";
// Whether a QQQ strategy may hold something now, so that its contracts are read live: it is
// on, still managed after a pause, counts open legs, or its count isn't known.
export const mayHold = (s) => isQqqSpread(s?.key) && (Boolean(s.controls?.running ?? s.running) || s.controls?.state === "managing_exits"
  || (s.holdings != null && s.holdings.open_legs !== 0));
// The two strategies that can hold QQQ options on the same day.
export const isQqqSpread = (key) => key === RANGE_EDGE_KEY || key === "qqq_credit_spread";

// The server's reason it can't be switched on, for its card. The other cards keep theirs
// as hover text, as before.
export const cardReason = (s) =>
  (s?.key === RANGE_EDGE_KEY && s.controls?.state === "blocked" && s.controls.blocked_reason) || null;

// "N of M on" counts the strategies that can be on. Range-edge joins the count when the
// server lets it be switched on, so nothing looks missing until then.
export const countedStrategies = (strategies) => strategies.filter((s) => !cardReason(s));

// The live-positions rows that make up the day's totals. A strategy that can't trade has
// only zeros, and a zero must not stand in for others that can't be read.
export function countedRows(rows, strategies) {
  const out = new Set((strategies || []).filter(cardReason).map((s) => s.key));
  return rows && out.size ? Object.fromEntries(Object.entries(rows).filter(([key]) => !out.has(key))) : rows;
}

// Where the listed strategies trade, for the page's top line. One that isn't connected
// says so on its own Details page, not beside "Alpaca live".
export const NOT_CONNECTED = "Not connected";
export const executionsOf = (strategies) =>
  [...new Set(strategies.map((s) => s.execution).filter((e) => e && e !== NOT_CONNECTED))];

const spreads = (n) => `${n} spread${n === 1 ? "" : "s"}`;
const days = (n) => `${n} day${n === 1 ? "" : "s"}`;
const whole = (n) => Number.isInteger(n) && n >= 0;

// This limit only ever holds range-edge back; the server never reduces the main spread by it.
export const NO_EDGE_ENTRIES = "No range-edge entries";
export const MAIN_NOT_LIMITED = "The main spread isn't limited by this. To stop it, press Pause on it.";
export const ZERO_WARNING = "The limit for both is 0, so range-edge won't open a trade.";

// The limit for both QQQ spreads, from a cap answer's `pair`: {limit, zero, follows, loss, full, tight}
// or null when there is none (the main spread is the only QQQ strategy).
export function pairView(pair) {
  if (!pair) return null;
  const known = pair.known === true;
  // While it follows the main spread, 0 is the main spread's own cap: that one does stop both.
  const saved0 = known && pair.limit === 0 && pair.follows_main !== true;
  const limit = !known ? "Unknown right now"
    : pair.limit == null ? "No limit"
    : pair.limit === 0 ? (saved0 ? NO_EDGE_ENTRIES : "No new entries")
    : `At most ${spreads(pair.limit)} per day`;
  return {
    limit,
    zero: saved0 ? MAIN_NOT_LIMITED : null,
    follows: known && pair.follows_main === true ? "Follows the main spread's limit" : null,
    loss: `Most both can lose today: ${Number.isFinite(pair.max_loss_today) ? `${usd(pair.max_loss_today)}, before fees` : "unknown"}`,
    // The main spread uses all of a real limit, so nothing is left for range-edge.
    full: known && pair.limit > 0 && pair.room === 0,
    // A limit of 1 never leaves room for both, whatever the main spread does today.
    tight: known && (pair.limit === 1 || (pair.limit > 0 && pair.room === 0)),
  };
}

export const NO_ROOM = "No room today: the main spread uses the whole limit.";
export const LIMIT_WARNING = "With this limit, range-edge trades only on days the main spread doesn't. To trade both, raise the limit for both.";

// The same warning when it is being switched on; null when it doesn't apply.
export function switchNote(s, pair) {
  if (s?.key !== RANGE_EDGE_KEY || (s.controls?.running ?? s.running)) return null;
  if (pair?.known === true && pair.limit === 0) return ZERO_WARNING;
  return pairView(pair)?.tight ? LIMIT_WARNING : null;
}

// How far the day's strikes were moved away from the main spread's, or null when they
// weren't, or aren't set yet.
export function movedText(session) {
  const n = session?.moved_by ?? session?.today?.moved_by;
  if (!Number.isInteger(n) || n < 1) return null;
  const far = n === 1 ? "one strike" : n === 2 ? "two strikes" : `${n} strikes`;
  return `Sold ${far} further out, so it doesn't share a contract with the main spread.`;
}

const dayLabel = (iso) => (/^\d{4}-\d{2}-\d{2}$/.test(iso || "")
  ? new Date(iso + "T12:00:00Z").toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }) : null);

// Real prices recorded while the strategy is off, against the backtest's. The days it
// couldn't have been sold are left out of the average, so they are always said beside it.
export function priceRecordText(r) {
  if (!r) return null;
  const until = dayLabel(r.to) ? ` to ${dayLabel(r.to)}` : "";
  const gap = r.gap_cents;
  const size = Number.isFinite(gap) ? `${Math.abs(gap).toLocaleString("en-US", { maximumFractionDigits: 1 })}¢` : null;
  const lines = [!whole(r.days) ? `Real prices so far${until}: number of days unknown.`
    : r.days === 0 ? `Real prices so far${until}: no day could be compared with the backtest yet.`
    : `Real prices so far: ${days(r.days)}${until}, on average ${size == null ? "an unknown amount from"
      : Math.abs(gap) < 0.05 ? "the same as" : `${size} ${gap > 0 ? "below" : "above"}`} the backtest.`];
  if (r.no_credit_days > 0) lines.push(`${days(r.no_credit_days)} couldn't have been sold at all and ${r.no_credit_days === 1 ? "isn't" : "aren't"} in the average.`);
  if (r.not_comparable > 0) lines.push(`${days(r.not_comparable)} couldn't be compared.`);
  return lines.join(" ");
}
