// What the chart may say about broker positions. "None" is only ever said after a
// successful read: null means the broker couldn't be read, and an older server sends an
// empty list with a note for that same case.
export function positionsState(reply) {
  const note = reply?.note || null;
  const list = Array.isArray(reply?.positions) ? reply.positions : null;
  if (list === null || (!list.length && note)) return { positions: null, note };
  return { positions: list, note: null };
}

// The line shown instead of the table, or null when there are rows to show. Positions are
// undefined until the first reply, so a page that is still loading raises no alarm.
export function positionsMessage(positions, note) {
  if (positions === undefined) return "Loading positions…";
  if (positions == null) return `Positions unavailable, check Alpaca${note ? `: ${String(note).replace(/\.+$/, "")}` : ""}.`;
  return positions.length ? null : "No open positions.";
}
