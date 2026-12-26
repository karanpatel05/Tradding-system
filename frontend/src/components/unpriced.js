// Trades that closed with no known exit price (a Kill can close one before its fill price
// is read). Their P&L is unknown, never $0: a figure that leaves them out says so, and a
// figure with nothing else in it shows as unknown. The server counts positions, so one
// spread or fly is one trade. An older server sends no count, and then nothing shows.
export const PRICE_UNKNOWN = "price unknown";

export const unpricedCount = (row, key = "unpriced_count") =>
  Number.isInteger(row?.[key]) && row[key] > 0 ? row[key] : 0;

export const sumUnpriced = (rows, key) => (rows || []).reduce((n, row) => n + unpricedCount(row, key), 0);

const trades = (n) => `${n} trade${n === 1 ? "" : "s"}`;

// The note beside a figure: "excludes 1 trade, price unknown", or "1 trade, price
// unknown" when nothing in it has a price. Null when there is nothing to say.
export function unpricedNote(n, known = true) {
  if (!n) return null;
  return `${known ? "excludes " : ""}${trades(n)}, ${PRICE_UNKNOWN}`;
}
