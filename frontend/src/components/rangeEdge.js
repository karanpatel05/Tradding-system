// The QQQ range-edge spread beside the main QQQ spread (ADR-0032): the words for what the
// two share. Pure. A number the server doesn't know is null and reads as unknown, never 0.
import { usd } from "./money.js";

export const RANGE_EDGE_KEY = "qqq_range_edge";
export const BOTH_KEY = "qqq_both";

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

// The limit for both QQQ spreads, from a cap answer's `pair`: {limit, follows, loss, full}
// or null when there is none (the main spread is the only QQQ strategy).
export function pairView(pair) {
  if (!pair) return null;
  const known = pair.known === true;
  const limit = !known ? "Unknown right now"
    : pair.limit == null ? "No limit"
    : pair.limit === 0 ? "No new entries"
    : `At most ${spreads(pair.limit)} per day`;
  return {
    limit,
    follows: known && pair.follows_main === true ? "Follows the main spread's limit" : null,
    loss: `Most both can lose today: ${Number.isFinite(pair.max_loss_today) ? `${usd(pair.max_loss_today)}, before fees` : "unknown"}`,
    // The main spread uses all of a real limit, so nothing is left for range-edge.
    full: known && pair.limit > 0 && pair.room === 0,
  };
}

export const NO_ROOM = "No room today: the main spread uses the whole limit.";
export const LIMIT_WARNING = "With this limit, range-edge trades only on days the main spread doesn't. To trade both, raise the limit for both.";

// The same warning when it is being switched on; null when it doesn't apply.
export const switchNote = (s, pair) =>
  (s?.key === RANGE_EDGE_KEY && !(s.controls?.running ?? s.running) && pairView(pair)?.full ? LIMIT_WARNING : null);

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

export const STOP_NOTE = "Closes both QQQ spreads. To stop only one, use its own switch; an open spread is then held to expiry.";

// Whether to say beside Emergency stop that it closes both. Left out only when the server
// clearly says that range-edge is off and holds nothing; anything unclear shows it.
export function stopClosesBoth(directory, error) {
  if (!Array.isArray(directory?.strategies)) return Boolean(error);
  const s = directory.strategies.find((x) => x?.key === RANGE_EDGE_KEY);
  if (!s) return false;
  const c = s.controls, h = s.holdings;
  const idle = c && c.running === false && c.state !== "managing_exits" && s.status !== "exiting"
    && h && h.available !== false && h.open_legs === 0 && !h.pending_settlement
    && !(directory.notices || []).some((n) => n?.strategy_key === RANGE_EDGE_KEY);
  return !idle;
}
