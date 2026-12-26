// The Alpaca account mode the server runs in (ARCHITECT's live-mode spec §6), from
// GET /api/system/status `mode`. Four states, and FAIL SAFE (CODE REVIEWER on #174):
// - "paper": only when the server explicitly says so;
// - "live": real money;
// - "invalid": an unusable ALPACA_ACCOUNT_MODE (the trader refuses to start);
// - "unknown": no answer yet, an error, a 401 (an expired login), a missing field or an
//   unrecognised value. Unknown is treated like live for every safeguard (the
//   real-money confirmations stay on) and shows an amber "Mode unknown" badge.
// Pure helpers, shared by the badge, the broker labels and the confirmations.

import { BRAND_NAME } from "./brand.js";

export function accountModeOf(status) {
  const m = status?.mode;
  return m === "paper" || m === "live" || m === "invalid" ? m : "unknown";
}

export const isLive = (mode) => mode === "live";
export const isPaper = (mode) => mode === "paper";
// Real-money safeguards apply unless the server has said "paper".
export const needsRealMoneyCare = (mode) => !isPaper(mode);

// The account name for labels: "Alpaca live" / "Alpaca paper", or plain "Alpaca" when
// the mode isn't known.
export const brokerLabel = (mode) =>
  isLive(mode) ? "Alpaca live" : isPaper(mode) ? "Alpaca paper" : mode === "invalid" ? "Alpaca (mode invalid)" : "Alpaca";

// The toolbar badge: text, tone and an explanation. trader false has several causes (a live
// startup check, an invalid mode, another backend holding the lock, a process not started
// as the live service), so the badge gives the server's trader_reason, never a fixed cause.
export function modeBadge(status) {
  const mode = accountModeOf(status);
  const off = status?.trader === false;
  const why = status?.trader_reason ? `: ${status.trader_reason}` : "";
  if (mode === "unknown") {
    return { tone: "unknown", text: "Mode unknown", title: "The account mode can't be read right now; treat actions as real money" };
  }
  if (mode === "invalid") return { tone: "live", text: "Mode invalid — trading off", title: `ALPACA_ACCOUNT_MODE is not paper or live${why}` };
  if (mode === "live") {
    if (off) return { tone: "live", text: "LIVE — trading off", title: `Not trading${why}` };
    if (status?.live_keys_set === false) return { tone: "live", text: "LIVE — keys missing", title: "Live mode without live Alpaca keys" };
    return { tone: "live", text: "LIVE — real money", title: "Orders go to the live Alpaca account" };
  }
  if (off) return { tone: "paper", text: "PAPER — trading off", title: `Not trading${why}` };
  return { tone: "paper", text: "PAPER", title: "Orders go to the Alpaca paper account" };
}

// The browser tab title: "LIVE · " in live mode, "MODE? · " when the mode isn't known.
export function pageTitle(mode, base = BRAND_NAME) {
  if (isLive(mode)) return `LIVE · ${base}`;
  if (!isPaper(mode)) return `MODE? · ${base}`;
  return base;
}

// The extra line a confirmation shows unless the server has said paper; null in paper.
// `action` names what the button does ("close every app position at market", …).
export function realMoneyWarning(mode, action) {
  if (isPaper(mode)) return null;
  if (isLive(mode)) return `Real money: this will ${action} on the live Alpaca account.`;
  return `Account mode unknown: this may ${action} with real money. Check the mode badge first.`;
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

// Order routing (ENABLE_LIVE_ORDERS) from a status payload: true, false, or null when
// unknown (no field). Unknown is shown as unknown, never as "off".
export const liveOrdersOf = (status) =>
  typeof status?.live_orders_enabled === "boolean" ? status.live_orders_enabled : null;
