// The On/Off switch for a strategy (replaces Start/Pause). ON = start (real-money confirm
// unless the server says paper); OFF = the existing Pause: no new entries, open positions
// keep being managed as usual. Pure, so it can be tested without React.
import { realMoneyWarning } from "./accountMode.js";
import { canToggle, strategyStatus } from "./strategyData.js";
import { isQqqSpread } from "./rangeEdge.js";

export const CLOSE_AT_ALPACA = "To close an open trade, use Alpaca. Pause first.";
// Paused already, with a trade or an order still being looked after ("exiting" on the
// server): there is no Pause left to press.
export const isPausing = (s) => s?.controls?.state === "managing_exits" || s?.status === "exiting";
// The server doesn't say whether a trade is open or an order is still on its way.
export const ON_ITS_WAY = "an order on its way can still fill, and an open trade is still managed";
// On a strategy's card while it holds a position.
export const closePosition = (s) => (isPausing(s) ? "It is paused. To close the position, close it at Alpaca."
  : "Pause ends new trades. To close the position, press Pause first, then close it at Alpaca.");
export const OFF_TEXT = "Stops new trades. An order that is already on its way can still fill. The app tells you, and you can check Alpaca.";
export const STAYS_OPEN = "An open trade stays open and is managed as usual (QQQ holds to expiry).";
const NOT_NOTICED = "The app doesn't notice that yet: it keeps showing the trade, and its profit here will be wrong until it's corrected.";
// The two QQQ strategies: a whole spread is booked, nothing less.
const BOOKED = "The app books that within about five minutes while it is running. If you close only a part or one leg, or sell shares you were given, it isn't booked: the result here isn't right until it's corrected.";
export const closeByHand = (s) => `${isPausing(s) ? "It is paused. To close it," : "To close it, press Pause first, then"} close all its legs together at Alpaca. ${isQqqSpread(s?.key) ? BOOKED : NOT_NOTICED}`;

// {on, enabled, title, confirm: {lines, label, realMoney}} for a directory or detail row.
export function switchModel(s, mode) {
  const c = s?.controls;
  const on = Boolean(c?.running ?? s?.running);
  const allowed = !s ? false : c ? Boolean(on ? c.can_pause : c.can_start) : canToggle(s);
  const enabled = Boolean(s) && allowed;
  const st = s ? strategyStatus(s) : { label: "" };
  const title = enabled ? undefined : (c?.blocked_reason || st.title || (s?.external_runner ? "Runs outside this app" : "Not available right now"));
  if (on) return { on, enabled, title, confirm: { lines: [OFF_TEXT, STAYS_OPEN, closeByHand(s)], label: "Pause", realMoney: false } };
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
