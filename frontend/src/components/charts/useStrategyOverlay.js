// The strategy P&L overlay for one chart symbol (ADR-0028), polled every 5 s while the
// page is visible and a pane shows the symbol; nothing while hidden. Panes showing the
// same symbol share one request. A 404 (server without the endpoint yet) backs off to
// once a minute and shows nothing; other failures keep the last answer and say so.
import { useEffect, useState } from "react";
import { api } from "../../api.js";

const POLL_MS = 5000;
const MISSING_MS = 60000;
const entries = new Map(); // symbol -> { state, listeners:Set, timer, inflight }

const initial = { overlay: null, error: null, missing: false };

function entryFor(symbol) {
  if (!entries.has(symbol)) entries.set(symbol, { state: initial, listeners: new Set(), timer: null, inflight: false });
  return entries.get(symbol);
}

function publish(e, state) {
  e.state = state;
  e.listeners.forEach((fn) => fn(state));
}

function schedule(symbol, delay) {
  const e = entryFor(symbol);
  clearTimeout(e.timer);
  e.timer = e.listeners.size ? setTimeout(() => poll(symbol), delay) : null;
}

function poll(symbol) {
  const e = entryFor(symbol);
  if (!e.listeners.size || e.inflight) return;
  if (typeof document !== "undefined" && document.visibilityState === "hidden") {
    schedule(symbol, POLL_MS); // wait while hidden; visibilitychange polls at once on return
    return;
  }
  e.inflight = true;
  api.chartOverlay(symbol).then(
    (overlay) => { publish(e, { overlay, error: null, missing: false }); schedule(symbol, POLL_MS); },
    (err) => {
      if (err?.status === 404) { publish(e, { overlay: null, error: null, missing: true }); schedule(symbol, MISSING_MS); return; }
      publish(e, { ...e.state, error: err?.message || "Overlay unavailable" });
      schedule(symbol, POLL_MS);
    },
  ).finally(() => { e.inflight = false; });
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") entries.forEach((e, symbol) => { if (e.listeners.size) poll(symbol); });
  });
}

export function useStrategyOverlay(symbol, enabled = true) {
  const [state, setState] = useState(() => (symbol ? entryFor(symbol).state : initial));
  useEffect(() => {
    if (!symbol || !enabled) { setState(initial); return undefined; }
    const e = entryFor(symbol);
    e.listeners.add(setState);
    setState(e.state);
    if (e.listeners.size === 1) poll(symbol);
    return () => {
      e.listeners.delete(setState);
      if (!e.listeners.size) { clearTimeout(e.timer); e.timer = null; }
    };
  }, [symbol, enabled]);
  return state;
}
