// Pure helpers for one backtest day's trade detail (XSP iron fly legs or a QQQ
// credit spread), as served by GET .../backtest/reports/{id}/trades.

const RIGHT = { C: "call", P: "put" };

// "Sell 500 call", "Buy 510 call", …
export function legLabel(leg) {
  return `${leg.action === "sell" ? "Sell" : "Buy"} ${formatStrike(leg.strike)} ${RIGHT[leg.right] ?? leg.right}`;
}

export function formatStrike(strike) {
  return Number.isInteger(strike) ? String(strike) : strike.toFixed(2);
}

// Net premium per share at entry: short premiums received minus wings paid.
export function netCredit(legs) {
  const cents = legs.reduce((sum, leg) => sum + (leg.action === "sell" ? 1 : -1) * Math.round(leg.entry * 1e4), 0);
  return cents / 1e4;
}

// Dollar P&L of one leg for one contract (100 shares).
export function legPnl(leg) {
  const points = (leg.action === "sell" ? 1 : -1) * (Math.round(leg.entry * 1e4) - Math.round(leg.exit * 1e4));
  return (points * 100) / 1e4;
}

export function exitLabel(leg) {
  if (leg.exit_method === "stop") return "Stopped";
  return leg.exit > 0 ? "Expired in the money" : "Expired worthless";
}

const QQQ_EXIT = {
  bar: "15:50 ET close",
  intrinsic: "Intrinsic value",
  // Hold-to-expiry series (ADR-0022): settled at expiry; a pin day is held and assigned
  // at the 16:00 close (the underlying finished between the strikes).
  expiry: "Held to expiry",
  expiry_pin: "Pin day: held, assigned at the 16:00 close",
};
export const qqqExitLabel = (method) => QQQ_EXIT[method] ?? method ?? "—";

// "missing_paired_entry" → "Missing paired entry"
export function reasonLabel(reason) {
  if (!reason) return "";
  const text = String(reason).replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}
