import { useCallback, useEffect, useRef, useState } from "react";
import { nextSessionClose } from "./sessionCalendar.js";

// Price alerts for the chart. They live in this browser, are checked against fresh
// live quotes while the chart is open, and only notify: nothing here places orders.
const KEY = "trading.chart.alerts.v1";
export const CONDITIONS = [
  ["crossing_up", "Crossing up"], ["crossing_down", "Crossing down"], ["crossing", "Crossing"],
  ["above", "Greater than"], ["below", "Less than"],
];
export const conditionLabel = c => (CONDITIONS.find(x => x[0] === c) || [c, c])[1];

// When an "end of session" alert expires comes from the server's NYSE calendar
// (sessionCalendar.js): no holiday list here. Unknown close → no expiry yet; the engine
// fills it in on a later poll (fail closed: never a guessed close).
// Does moving from `prev` to `price` trigger this alert? A crossing needs a prior
// price, so the first quote after loading never fires a crossing alert.
export function shouldFire(alert, prev, price) {
  const v = alert.value;
  if (price == null || !Number.isFinite(price)) return false;
  switch (alert.condition) {
    case "crossing_up": return prev != null && prev < v && price >= v;
    case "crossing_down": return prev != null && prev > v && price <= v;
    case "crossing": return prev != null && ((prev < v && price >= v) || (prev > v && price <= v));
    case "above": return price > v && !(prev != null && prev > v);
    case "below": return price < v && !(prev != null && prev < v);
    default: return false;
  }
}

function load() {
  try { const a = JSON.parse(localStorage.getItem(KEY)); return Array.isArray(a) ? a : []; } catch { return []; }
}

export function useAlerts() {
  const [alerts, setAlerts] = useState(load);
  useEffect(() => { try { localStorage.setItem(KEY, JSON.stringify(alerts)); } catch { /* private mode */ } }, [alerts]);
  return [alerts, setAlerts];
}

// One shared AudioContext, created from a user click (Create) so autoplay rules allow it.
let audio = null;
export function unlockSound() {
  try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); audio.resume?.(); } catch { audio = null; }
}
// Returns whether a sound actually played; the caller falls back to a toast if not.
function beep() {
  if (!audio || audio.state !== "running") return false;
  try {
    const o = audio.createOscillator(), g = audio.createGain();
    o.frequency.value = 880; g.gain.setValueAtTime(0.12, audio.currentTime);
    g.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + 0.5);
    o.connect(g).connect(audio.destination); o.start(); o.stop(audio.currentTime + 0.5);
    return true;
  } catch { return false; }
}

// One poll of alert processing (pure). Expiry is checked on every poll, live or not.
// Only fresh live quotes can fire; a stale or missing feed clears the previous prices
// so a recovering feed cannot fire a crossing from an old price.
export function stepAlerts(alerts, prev, quotes, now = Date.now(), close = null) {
  const live = quotes.live && !quotes.stale;
  const fired = [];
  const next = alerts.map(a => {
    if (!a.active) return a;
    // An end-of-session alert made while the close was unknown gets it once known. It
    // takes the close known at fill time: in the rare case the session ended meanwhile
    // (made at 12:58 on a half day, filled after 13:00) that's the next session's close.
    if (a.expiry === "session" && a.expires == null && close != null) a = {...a, expires: close};
    if (a.expires && now > a.expires) return {...a, active: false, status: "Expired"};
    if (!live) return a;
    const price = quotes.quotes?.[a.symbol]?.price;
    if (!shouldFire(a, prev[a.symbol], price)) return a;
    fired.push({...a, price});
    return a.trigger === "every" ? {...a, lastFired: now, fires: (a.fires || 0) + 1}
      : {...a, active: false, status: "Triggered", lastFired: now, fires: (a.fires || 0) + 1};
  });
  let nextPrev = {};
  if (live) {
    nextPrev = {...prev};
    for (const [s, q] of Object.entries(quotes.quotes || {})) if (q?.price != null) nextPrev[s] = q.price;
  }
  return { alerts: next, fired, prev: nextPrev, changed: next.some((a, i) => a !== alerts[i]) };
}

// Re-arm an alert, giving an end-of-session alert the next session close (null while
// unknown; stepAlerts fills it in).
export function rearm(alert, now = Date.now(), close = nextSessionClose(now)) {
  return {...alert, active: true, status: "Active", expires: alert.expiry === "never" ? null : (close ?? null)};
}

export function stepAlertTicks(alerts, prev, ticks, now = Date.now(), close = null) {
  const original = alerts;
  const fired = [];
  for (const { symbol, price, updatesPrice } of ticks) {
    if (updatesPrice === false) continue;
    const step = stepAlerts(alerts, prev, { live: true, quotes: { [symbol]: { price } } }, now, close);
    if (step.changed) alerts = step.alerts;
    prev = step.prev;
    fired.push(...step.fired);
  }
  return { alerts, prev, fired, changed: original !== alerts };
}

export function useAlertEngine(alerts, setAlerts, notify) {
  const prev = useRef({});
  const latest = useRef(null);
  latest.current = { alerts, notify };
  // Browsers only allow audio after a user gesture. After a reload, unlock it on the
  // first click or key press while any sound alert is active.
  const wantsSound = alerts.some(a => a.active && a.sound);
  useEffect(() => {
    if (!wantsSound || audio?.state === "running") return;
    const unlock = () => unlockSound();
    window.addEventListener("pointerdown", unlock, {once: true, capture: true});
    window.addEventListener("keydown", unlock, {once: true, capture: true});
    return () => { window.removeEventListener("pointerdown", unlock, true); window.removeEventListener("keydown", unlock, true); };
  }, [wantsSound]);
  // Process the batch on delivery so even two crossings between React paints
  // can fire. Keep the resulting alert state for another batch in the same turn.
  return useCallback((quotes, ticks) => {
    const now = Date.now(), close = nextSessionClose(now);
    const step = ticks
      ? stepAlertTicks(latest.current.alerts, prev.current, ticks, now, close)
      : stepAlerts(latest.current.alerts, prev.current, quotes, now, close);
    prev.current = step.prev;
    if (step.changed) {
      latest.current.alerts = step.alerts;
      setAlerts(step.alerts);
    }
    step.fired.forEach(a => {
      const played = a.sound ? beep() : false;
      // A sound-only alert that cannot play (audio still locked) still shows a toast.
      if (a.inApp || (a.sound && !played)) latest.current.notify(a, a.sound && !played);
    });
  }, [setAlerts]);
}
