// The next regular-session close (and open) from the server's NYSE calendar
// (/api/market/status next_session_close / next_session_open, ADR-0027). The chart
// never keeps its own holiday list: when the server hasn't answered, or its calendar
// can't (null past its horizon), the close is unknown and callers leave expiry unset.
import { useEffect } from "react";
import { api } from "../../api.js";

const REFRESH_MS = 5 * 60 * 1000;
const RETRY_MS = 15000; // at most one status request per 15 s from nextSessionClose
const state = { close: null, open: null, at: 0, inflight: null };

// An ISO time with offset → ms, or null.
export function parseTime(iso) {
  if (typeof iso !== "string" || !iso) return null;
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
}

export function applyStatus(status) {
  state.close = parseTime(status?.next_session_close);
  state.open = parseTime(status?.next_session_open);
}

export function refreshSessionCalendar(now = Date.now()) {
  if (state.inflight) return state.inflight;
  // Stamp the attempt, not just a success: a failing server must not be retried on
  // every call (every alert poll and countdown render would otherwise send one).
  state.at = now;
  state.inflight = api.marketStatus()
    .then((s) => applyStatus(s), () => { /* keep the last answer; unknown stays unknown */ })
    .finally(() => { state.inflight = null; });
  return state.inflight;
}

// The next session close after `now` (ms), or null when unknown. A cached close that
// has passed is not reused: it asks the server again and answers null meanwhile.
export function nextSessionClose(now = Date.now()) {
  if (state.close != null && state.close > now) return state.close;
  if (now - state.at > RETRY_MS) refreshSessionCalendar(now);
  return null;
}

// Keeps the calendar fresh while the chart is open.
export function useSessionCalendar() {
  useEffect(() => {
    refreshSessionCalendar();
    const id = setInterval(refreshSessionCalendar, REFRESH_MS);
    return () => clearInterval(id);
  }, []);
}

// Tests only.
export function __resetSessionCalendar() {
  state.close = null; state.open = null; state.at = 0; state.inflight = null;
}
