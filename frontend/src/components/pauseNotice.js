// What came of the last pause of each strategy. It stays until the user closes it or turns
// the strategy on again, also when another page was open in between.
import { ON_ITS_WAY } from "./strategySwitch.js";

// The pause's answer in words: {tone: "ok" | "warn", text}. `entry` (QQQ) says what became of
// an entry order; without it (XSP, an older server) the general words stand.
export function pauseAnswer(result) {
  const parts = ["Paused."];
  let warn = Boolean(result?.note);
  const entry = result?.entry;
  if (entry) {
    // Unknown is treated like "may fill".
    if (entry.order_may_fill !== false) warn = true;
    const text = typeof entry.text === "string" ? entry.text.trim() : "";
    if (text) parts.push(text);
    else if (entry.order_may_fill !== false) parts.push("An entry order may still fill. Check Alpaca.");
  } else if (result?.status === "exiting") {
    parts.push(`${ON_ITS_WAY.charAt(0).toUpperCase()}${ON_ITS_WAY.slice(1)}.`);
  }
  if (result?.note) parts.push(`${result.note.replace(/\.+$/, "")}.`);
  return { tone: warn ? "warn" : "ok", text: parts.join(" ") };
}

export const pauseFailed = (err) => ({ tone: "error",
  text: `Pause couldn't be confirmed. Check Alpaca.${err?.message ? ` (${err.message})` : ""}` });

// A pause normally answers within about 8 seconds. With no answer at all it isn't confirmed;
// the request itself may still arrive, so nothing is cancelled here.
export const ANSWER_MS = 20000;
export function within(promise, ms = ANSWER_MS) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`no answer after ${Math.round(ms / 1000)} seconds`)), ms);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

let notices = {};
const listeners = new Set();
const set = (next) => { notices = next; listeners.forEach((fn) => fn()); };
export const readNotices = () => notices;
export const subscribeNotices = (fn) => { listeners.add(fn); return () => listeners.delete(fn); };
export const closeNotice = (key) => { const { [key]: _gone, ...rest } = notices; set(rest); };

// Pause one strategy and keep its answer. Never throws: a failure is an answer too.
export async function pauseStrategy(key, stop) {
  let said;
  try {
    said = pauseAnswer(await within(stop(key)));
  } catch (err) {
    said = pauseFailed(err);
  }
  set({ ...notices, [key]: said });
}
