// A trade the user closed at Alpaca, not through this app. The server notices it from the
// filled orders and books a whole spread; anything else it only marks. Pure.
import { isQqqSpread } from "./rangeEdge.js";
import { unpricedCount } from "./unpriced.js";

// null, "waiting" (noticed, no result yet) or "booked". `row` is a live-positions row or a
// session: both carry the same two fields. The second is only there while it isn't booked.
export const closedOutside = (row) => (row?.closed_outside !== true ? null : row.closed_outside_booked === false ? "waiting" : "booked");

// The sentence for a card or page. `openLegs`: what the app still lists. When the closes can't
// be counted (the user also traded one of the contracts), the server lists the whole spread
// although it may be gone, so the page never says that something is still held.
export function closedOutsideText(row, openLegs = 0) {
  const state = closedOutside(row);
  if (!state) return null;
  if (state === "booked") return "Closed at Alpaca, and booked at the prices Alpaca reports.";
  return openLegs > 0
    ? "Closed at Alpaca, all or a part of it; not booked yet. The result isn't known. What the app still lists may no longer be held: check Alpaca before you close anything."
    : "Closed at Alpaca, not booked yet. The result isn't known. A whole spread closed together is booked within about five minutes while the app is running; a part or one leg isn't booked by itself.";
}

// Journal: the QQQ strategies whose trade of that day has no booked result. Its trades are
// still "open" in the records, but that doesn't mean they are held.
const unbooked = (row) => new Set((Array.isArray(row?.by_strategy) ? row.by_strategy : [])
  .filter((s) => isQqqSpread(s?.key) && unpricedCount(s) > 0).map((s) => s.key));
export const NOT_BOOKED = "not booked";
export const hasUnbooked = (day) => (day?.trades || []).some((t) => tradeStatus(t, day) === NOT_BOOKED);
export const tradeStatus = (trade, day) => (trade.status === "open" && unbooked(day).has(trade.strategy_key) ? NOT_BOOKED : trade.status);
// "2 open" or "2 not booked". The calendar has one count of legs for all strategies, and leaves
// a strategy with nothing but a held trade out of its list; a QQQ trade has two legs. Any
// more than those may be held by another strategy.
export function openText(row) {
  if (!(row?.open_count > 0)) return null;
  const left = unbooked(row);
  const legs = 2 * (row.by_strategy || []).reduce((n, s) => n + (left.has(s?.key) ? unpricedCount(s) : 0), 0);
  if (!left.size) return `${row.open_count} open`;
  return row.open_count <= legs ? `${row.open_count} ${NOT_BOOKED}` : `${row.open_count} open or ${NOT_BOOKED}`;
}
