// The Alpaca account mode the server runs in (ARCHITECT's live-mode spec §6), from
// /health `mode`: "live" (real money), "paper", or "invalid" (an unusable
// ALPACA_ACCOUNT_MODE; the trader refuses to start). An older server without the field
// is paper. Pure helpers, shared by the badge, the broker labels and the confirmations.

export const accountModeOf = (health) =>
  health?.mode === "live" ? "live" : health?.mode === "invalid" ? "invalid" : "paper";
export const isLive = (mode) => mode === "live";

// "Alpaca live" / "Alpaca paper", for labels that name the broker account.
export const brokerLabel = (mode) => (isLive(mode) ? "Alpaca live" : mode === "invalid" ? "Alpaca (mode invalid)" : "Alpaca paper");

// The toolbar badge: text, tone and an explanation. The trader may refuse to start (live
// startup check, an invalid mode): /health then reports trader false and why.
export function modeBadge(health) {
  const mode = accountModeOf(health);
  const off = health?.trader === false;
  const why = health?.trader_reason ? `: ${health.trader_reason}` : "";
  if (mode === "invalid") return { tone: "live", text: "Mode invalid — trading off", title: `ALPACA_ACCOUNT_MODE is not paper or live${why}` };
  if (mode === "live") {
    if (off) return { tone: "live", text: "LIVE — trading off", title: `The live startup check refused; nothing trades${why}` };
    if (health?.live_keys_set === false) return { tone: "live", text: "LIVE — keys missing", title: "Live mode without live Alpaca keys" };
    return { tone: "live", text: "LIVE — real money", title: "Orders go to the live Alpaca account" };
  }
  return { tone: "paper", text: "PAPER", title: "Orders go to the Alpaca paper account" };
}

// The browser tab title, prefixed "LIVE · " in live mode.
export const pageTitle = (mode, base = "Trading System") => (isLive(mode) ? `LIVE · ${base}` : base);

// The extra line a confirmation shows in live mode, or null in paper. `action` names what
// the button does ("close every position", "start QQQ First-Hour Credit Spread", …).
export function realMoneyWarning(mode, action) {
  if (!isLive(mode)) return null;
  return `Real money: this will ${action} on the live Alpaca account.`;
}

// Alpaca status chip from /api/auth/alpaca: `mode` and `host_ok` (the base URL is the
// mode's host); older servers send only `paper` (true on the paper host). Orders are
// refused ("writes locked") when the host doesn't match the mode.
export function brokerStatus(status, mode) {
  if (status == null) return { tone: "idle", text: "…" };
  const statusMode = status.mode === "live" || status.mode === "paper" ? status.mode
    : status.paper === true ? "paper" : null;
  const hostOk = typeof status.host_ok === "boolean" ? status.host_ok : statusMode != null && statusMode === mode;
  if (!hostOk || statusMode == null) return { tone: "down", text: "Alpaca · writes locked" };
  const ok = status.status === "ok";
  return { tone: ok ? "live" : "down", text: `${brokerLabel(statusMode)} · ${ok ? "ok" : "not connected"}` };
}
