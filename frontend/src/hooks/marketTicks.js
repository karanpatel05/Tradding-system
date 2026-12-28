import { wsUrl } from "../api.js";
import { sessionCloseReason, signalUnauthorized } from "../session.js";
import { createFeedRetry } from "./feedRetry.js";

// The market endpoint accepts up to 20 symbols. All panes on a page share these
// sockets, including two charts showing the same symbol at different intervals.
const MAX_SYMBOLS = 20;
const listeners = new Set();
const channels = new Map();
let reconcilePending = false;

// Every stream of this tab shares one retry (feedRetry.js). While prices are down a single
// stream tries; the others follow as soon as it works. Nothing is tried in a hidden tab.
const STEADY_MS = 10000; // connected this long without a trade also counts as working
const ANSWER_MS = 30000; // open this long without "connected": given up, like a failed try
const feed = createFeedRetry();
const feedListeners = new Set();
let retryTimer = null;
const hidden = () => globalThis.document?.visibilityState === "hidden";
globalThis.document?.addEventListener?.("visibilitychange", () => connectIdle());

// Since when live prices are missing (ms), or null.
export const pricesDownSince = () => (channels.size ? feed.downSince() : null);
export function subscribeFeed(listener) {
  feedListeners.add(listener);
  return () => feedListeners.delete(listener);
}
const publishFeed = () => feedListeners.forEach((fn) => fn(pricesDownSince()));

function connectIdle() {
  clearTimeout(retryTimer);
  const idle = [...channels.values()].filter((c) => !c.socket);
  if (!idle.length || hidden()) return;
  const trying = [...channels.values()].some((c) => c.socket && !c.steady);
  if (feed.failing() && trying) return;
  const wait = feed.waitMs();
  if (wait > 0) retryTimer = setTimeout(connectIdle, wait);
  else (feed.failing() ? idle.slice(0, 1) : idle).forEach((c) => c.connect());
}

function works(channel) {
  if (channel.steady) return;
  channel.steady = true;
  clearTimeout(channel.timer);
  feed.worked();
  publishFeed();
  connectIdle();
}

function publishStatus() {
  const ready = new Set();
  for (const channel of channels.values()) {
    if (channel.connected) for (const symbol of channel.symbols) ready.add(symbol);
  }
  for (const listener of listeners) {
    const connected = listener.symbols.every(symbol => ready.has(symbol));
    if (connected !== listener.connected) {
      listener.connected = connected;
      listener.onStatus(connected);
    }
  }
}

function openChannel(key, symbols) {
  const channel = { symbols, connected: false, steady: false, socket: null, timer: null };
  channels.set(key, channel);
  let pending = [];
  let frame = null;

  function flush() {
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    const batch = pending;
    pending = [];
    if (!batch.length) return;
    for (const listener of listeners) {
      const matches = batch.filter(tick => listener.wanted.has(tick.symbol));
      if (matches.length) listener.onTicks(matches);
    }
  }

  function connect() {
    const socket = new WebSocket(wsUrl() + "/market?symbols=" + encodeURIComponent(key));
    channel.socket = socket;
    const current = () => channels.get(key) === channel && channel.socket === socket;
    // A silent stream would otherwise hold up every other try of this tab.
    const giveUpLater = () => {
      clearTimeout(channel.timer);
      channel.timer = setTimeout(() => {
        if (!current()) return;
        ended();
        socket.close();
      }, ANSWER_MS);
    };
    giveUpLater();
    socket.onmessage = ({ data }) => {
      if (!current()) return;
      let message;
      try { message = JSON.parse(data); } catch { return; }
      if (message?.type === "status") {
        flush();
        channel.connected = message.connected === true;
        clearTimeout(channel.timer);
        if (!channel.connected) {
          // It should close now; if it doesn't, it is given up.
          channel.steady = false;
          giveUpLater();
        } else if (!channel.steady) {
          channel.timer = setTimeout(() => works(channel), STEADY_MS);
        }
        publishStatus();
      } else if (channel.connected && message?.type === "ticks" && Array.isArray(message.ticks)) {
        for (const tick of message.ticks) {
          if (tick && symbols.includes(tick.symbol) && Number.isSafeInteger(tick.time)
              && tick.time > 0 && Number.isFinite(tick.price) && tick.price > 0
              && Number.isFinite(tick.size) && tick.size > 0) pending.push(tick);
        }
        if (pending.length) works(channel);
        // Keep every print but update React at display speed. Bound the buffer
        // when the browser suspends animation frames in a background tab.
        if (pending.length >= 1024) flush();
        else if (pending.length && frame === null) frame = requestAnimationFrame(flush);
      }
    };
    function ended(ev) {
      flush();
      channel.connected = false;
      channel.steady = false;
      clearTimeout(channel.timer);
      publishStatus();
      // Refused for login (4401) or origin (4403): don't retry; the gate takes over.
      const reason = sessionCloseReason(ev?.code);
      if (reason) {
        signalUnauthorized(reason);
        return;
      }
      channel.socket = null;
      feed.failed();
      publishFeed();
      connectIdle();
    }
    socket.onclose = (ev) => { if (current()) ended(ev); };
    socket.onerror = () => socket.close();
  }
  channel.stop = () => {
    clearTimeout(channel.timer);
    flush();
    channel.socket?.close();
  };
  channel.connect = connect;
}

function scheduleSubscriptions() {
  if (reconcilePending) return;
  reconcilePending = true;
  queueMicrotask(() => {
    reconcilePending = false;
    const symbols = [...new Set([...listeners].flatMap(listener => listener.symbols))].sort();
    const groups = new Map();
    for (let i = 0; i < symbols.length; i += MAX_SYMBOLS) {
      const group = symbols.slice(i, i + MAX_SYMBOLS);
      groups.set(group.join(","), group);
    }
    for (const [key, channel] of channels) {
      if (!groups.has(key)) {
        channels.delete(key);
        channel.stop();
      }
    }
    for (const [key, group] of groups) {
      if (!channels.has(key)) openChannel(key, group);
    }
    connectIdle();
    publishStatus();
    publishFeed();
  });
}

export function subscribeMarketTicks(symbols, onTicks, onStatus) {
  if (!symbols.length) {
    onStatus(false);
    return () => {};
  }
  const listener = { symbols, wanted: new Set(symbols), onTicks, onStatus, connected: undefined };
  listeners.add(listener);
  scheduleSubscriptions();
  return () => {
    listeners.delete(listener);
    scheduleSubscriptions();
  };
}
