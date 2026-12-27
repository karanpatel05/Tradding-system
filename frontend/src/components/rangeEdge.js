// The QQQ range-edge spread beside the main QQQ spread (ADR-0032): the words for what the
// two share. Pure. A number the server doesn't know is null and reads as unknown, never 0.
import { usd } from "./money.js";

export const RANGE_EDGE_KEY = "qqq_range_edge";
export const BOTH_KEY = "qqq_both";

const spreads = (n) => `${n} spread${n === 1 ? "" : "s"}`;
const days = (n) => `${n} day${n === 1 ? "" : "s"}`;
const whole = (n) => Number.isInteger(n) && n >= 0;

// The limit for both QQQ spreads, from a cap answer's `pair`: {limit, follows, loss, noRoom}
// or null when there is none (the main spread is the only QQQ strategy).
export function pairView(pair) {
  if (!pair) return null;
  const known = pair.known === true;
  const limit = !known ? "Unknown right now: the saved limits can't be read"
    : pair.limit == null ? "No limit"
    : pair.limit === 0 ? "No new entries"
    : `At most ${spreads(pair.limit)} per day`;
  return {
    limit,
    follows: known && pair.follows_main === true ? "Follows the main spread's limit" : null,
    loss: `Most both can lose today: ${Number.isFinite(pair.max_loss_today) ? `${usd(pair.max_loss_today)}, before fees` : "unknown"}`,
    noRoom: known && pair.limit > 0 && pair.room === 0
      ? "No room today: the main spread uses the whole limit." : null,
  };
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
