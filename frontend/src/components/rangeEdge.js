// The QQQ range-edge spread (ADR-0032). Its first version is listed by the server but can't
// trade: always blocked, not connected to a broker, with no share, no cap and no budget.
export const RANGE_EDGE_KEY = "qqq_range_edge";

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
