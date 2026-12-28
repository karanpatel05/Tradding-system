// The On/Off switch for a strategy (replaces Start/Pause). ON = start (real-money confirm
// unless the server says paper); OFF = the existing Pause: no new entries, open positions
// keep being managed as usual. Pure, so it can be tested without React.
import { realMoneyWarning } from "./accountMode.js";
import { canToggle, strategyStatus } from "./strategyData.js";

export const CLOSE_AT_ALPACA = "To close an open trade, use Alpaca.";
export const OFF_TEXT = "Pause: no new entries. An open trade stays open and is managed as usual (QQQ holds to expiry).";

// {on, enabled, title, confirm: {lines, label, realMoney}} for a directory or detail row.
export function switchModel(s, mode) {
  const c = s?.controls;
  const on = Boolean(c?.running ?? s?.running);
  const allowed = !s ? false : c ? Boolean(on ? c.can_pause : c.can_start) : canToggle(s);
  const enabled = Boolean(s) && allowed;
  const st = s ? strategyStatus(s) : { label: "" };
  const title = enabled ? undefined : (c?.blocked_reason || st.title || (s?.external_runner ? "Runs outside this app" : "Not available right now"));
  if (on) return { on, enabled, title, confirm: { lines: [OFF_TEXT, CLOSE_AT_ALPACA], label: "Pause", realMoney: false } };
  const warning = realMoneyWarning(mode, `turn on ${s?.name || "this strategy"}, which trades`);
  return {
    on, enabled, title,
    confirm: warning
      ? { lines: [warning], label: "Turn on (real money)", realMoney: true }
      : { lines: ["Turn on: it enters at its next scheduled time."], label: "Turn on", realMoney: false },
  };
}

// The one wording for where a strategy's fund comes from (Strategies list and Details).
export const basisText = (basis) =>
  basis === "today" ? "Today's 09:30 snapshot" : basis === "projected" ? "Projected at live equity" : null;

// The one "is it on" rule across Strategies: the server's controls, else the legacy flag.
export const isOn = (s) => Boolean(s?.controls?.running ?? s?.running);
