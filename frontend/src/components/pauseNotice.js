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

// 503 with the server's own text: it holds new orders but couldn't save the pause. Its
// words stand as they are, and the strategy isn't shown as off: Pause must be pressed again.
const notSaved = (err) => err?.status === 503 && err.serverSaid === true;
export const pauseFailed = (err) => (notSaved(err) ? { tone: "error", text: err.message, again: true } : { tone: "error",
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
export const dropNotice = (key) => { const { [key]: _gone, ...rest } = notices; set(rest); };
// Closed by the user. That a pause wasn't saved is still remembered.
export const closeNotice = (key) => (notices[key]?.again ? set({ ...notices, [key]: { ...notices[key], closed: true } }) : dropNotice(key));
// The saved status, not the controls: those say "paused" as soon as the worker stopped, also
// when that couldn't be saved.
export const pauseIsSaved = (s) => s?.status === "stopped" || s?.status === "exiting";
// The strategy as its switch should show it: still on while its pause isn't saved.
export const withUnsavedPause = (s, all) => (all[s?.key]?.again && !pauseIsSaved(s)
  ? { ...s, running: true, status: "active", controls: { ...s.controls, state: "running", label: "Pause not saved", running: true, can_pause: true, can_start: false } } : s);

// The pauses still waiting for an answer, by strategy. Only that strategy's own switch is
// locked meanwhile: Pause is the only stop, so one slow answer must never block another.
const waiting = new Map();
let waitingKeys = {};
const setWaiting = () => { waitingKeys = Object.fromEntries([...waiting.keys()].map((k) => [k, true])); listeners.forEach((fn) => fn()); };
export const readWaiting = () => waitingKeys;

// Pause one strategy and keep its answer. Never throws: a failure is an answer too. Asked
// again while it waits (from another page, say), it joins the request already on its way.
export function pauseStrategy(key, stop) {
  if (!waiting.has(key)) {
    waiting.set(key, ask(key, stop).finally(() => { waiting.delete(key); setWaiting(); }));
    setWaiting();
  }
  return waiting.get(key);
}

async function ask(key, stop) {
  let said;
  try {
    said = pauseAnswer(await within(stop(key)));
  } catch (err) {
    said = pauseFailed(err);
    // Not saved before, and this try didn't settle it either.
    if (notices[key]?.again) said = { ...said, again: true };
  }
  set({ ...notices, [key]: said });
  return said;
}
