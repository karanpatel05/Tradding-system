// The Alpaca account mode the server runs in (ARCHITECT's live-mode spec §6):
// "live" (real money) or "paper". Read from /health `mode`; anything else, including an
// older server without the field, is paper. Pure helpers, shared by the badge, the
// broker labels and the real-money confirmations.

export const accountModeOf = (health) => (health?.mode === "live" ? "live" : "paper");
export const isLive = (mode) => mode === "live";

// "Alpaca live" / "Alpaca paper", for labels that name the broker account.
export const brokerLabel = (mode) => (isLive(mode) ? "Alpaca live" : "Alpaca paper");

// The browser tab title, prefixed "LIVE · " in live mode.
export const pageTitle = (mode, base = "Trading System") => (isLive(mode) ? `LIVE · ${base}` : base);

// The extra line a confirmation shows in live mode, or null in paper. `action` names what
// the button does ("close every position", "start QQQ First-Hour Credit Spread", …).
export function realMoneyWarning(mode, action) {
  if (!isLive(mode)) return null;
  return `Real money: this will ${action} on the live Alpaca account.`;
}

// Alpaca status chip: the server reports `mode` (live/paper) with its status; older servers
// send only `paper` (true on the paper host). `writesLocked` means the base URL isn't the
// mode's host, so orders are refused.
export function brokerStatus(status, mode) {
  if (status == null) return { tone: "idle", text: "…" };
  const statusMode = status.mode === "live" || status.mode === "paper" ? status.mode
    : status.paper === true ? "paper" : status.paper === false ? null : mode;
  if (statusMode == null || statusMode !== mode) return { tone: "down", text: "Alpaca · writes locked" };
  const ok = status.status === "ok";
  return { tone: ok ? "live" : "down", text: `${brokerLabel(statusMode)} · ${ok ? "ok" : "not connected"}` };
}
