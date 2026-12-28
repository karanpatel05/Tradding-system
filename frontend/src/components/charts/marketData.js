import { positionsState } from "./positionsState.js";
import { useEffect, useRef, useState } from "react";
import { api } from "../../api.js";
import { pricesDownSince, subscribeMarketTicks } from "../../hooks/marketTicks.js";
import { aggregate, applyTradeTicks, barIndexAt, normalizeBars, reconcileHistory } from "./chartMath.js";
import { getBars } from "./chartData.js";

// Chart intervals mapped to the candle interval the feed serves and how many of
// those make one chart bar. The feed has 1m/5m/15m/1d; 30m and 1h are built from 15m.
export const FEED_INTERVAL = {
  "1m": ["1m", 1], "5m": ["5m", 1], "15m": ["15m", 1],
  "30m": ["15m", 2], "1h": ["15m", 4], "1D": ["1d", 1],
};
// Full candle history shares market-data capacity with the live strategies.
// Selected panes refresh at these rates and background panes at most every 5 min.
const REFRESH_MS = { "1m": 60000, "5m": 60000, "15m": 120000, "1d": 600000 };
const BACKGROUND_MS = 300000;
// Quotes are asked for half as often while live prices are down.
const QUOTES_DOWN_MS = 30000;

// One fetch per (symbol, feed interval) shared by every pane that shows it.
const cache = new Map();
function loadFeed(symbol, feed, recovery = false) {
  const key = symbol + "|" + feed;
  const hit = cache.get(key);
  if (hit && (recovery ? hit.recovery && hit.pending : hit.pending || Date.now() - hit.at < REFRESH_MS[feed] - 1000)) {
    return hit.promise;
  }
  const entry = { at: Date.now(), recovery, pending: true };
  const fetchBars = () => api.marketBars(symbol, feed, recovery)
    .then(r => ({ bars: normalizeBars(r.bars || [], feed), note: r.note, archived: r.source === "archive" }))
    .catch(e => ({ bars: [], note: e.message || "Market data request failed." }));
  // A snapshot already in flight at the gap may predate the missing trades.
  entry.promise = (hit?.pending ? hit.promise.then(fetchBars) : fetchBars())
    .finally(() => { entry.pending = false; });
  cache.set(key, entry);
  return entry.promise;
}

// The archive already returns the requested chart interval, including 30m and 1h.
const pendingPreviews = new Map();
function loadPreview(symbol, interval) {
  const key = symbol + "|" + interval;
  if (!pendingPreviews.has(key)) {
    const request = api.marketBarsPreview(symbol, interval)
      .then(r => ({ bars: normalizeBars(r.bars || [], interval), note: r.note }))
      .catch(() => ({ bars: [] }))
      .finally(() => pendingPreviews.delete(key));
    pendingPreviews.set(key, request);
  }
  return pendingPreviews.get(key);
}

const emptyBars = { bars: null, live: false, streaming: false, stale: false, note: null };

export function subscribeBars(symbol, interval, publish, isBackground) {
  const [feed, factor] = FEED_INTERVAL[interval] || FEED_INTERVAL["5m"];
  const pendingVolume = new Map();
  let real = [], alive = true, received = false, version = 0, timer;
  let archiveBase = false, hasFeedHistory = false, feedAvailable = false;
  let previewPending = interval !== "1D", feedDone = false, note = null;
  let wasOnline = false, gap = false, requestId = 0, appliedId = 0;

  function show() {
    if (real.length) {
      publish({ bars: real, live: true, archived: archiveBase, streaming: received,
        stale: archiveBase || (!received && (!feedAvailable || gap)), note });
    } else if (feedDone && !previewPending) {
      publish({ bars: getBars(symbol, interval), live: false, streaming: false, stale: false, note });
    }
  }

  function acceptHistory(bars, archived, keepTradeClose, keepEarlier) {
    const previous = real.at(-1);
    // A reconnect or a second archive snapshot may cover only part of the
    // visible history. Keep the candles outside that response's coverage.
    const prefix = keepEarlier ? barIndexAt(real, bars[0].time - 1) + 1 : 0;
    const merged = reconcileHistory(bars, real, interval, keepTradeClose, pendingVolume);
    real = prefix ? real.slice(0, prefix).concat(merged) : merged;
    if (!previous || bars.at(-1).time >= previous.time) {
      archiveBase = archived && real.at(-1).lastTradeTime == null;
    }
    if (real.at(-1).lastTradeTime == null) received = false;
  }

  const unsubscribe = subscribeMarketTicks([symbol], ticks => {
    const previousTrade = real.at(-1)?.lastTradeTime;
    const next = applyTradeTicks(real, ticks, interval, pendingVolume);
    if (next === real) return;
    real = next;
    const latestTrade = real.at(-1).lastTradeTime;
    if (latestTrade != null && latestTrade !== previousTrade) {
      archiveBase = false;
      received = true;
      note = null;
    }
    version++;
    show();
  }, online => {
    if (online && gap) {
      gap = false;
      clearTimeout(timer);
      refresh(true);
    } else if (!online && wasOnline) {
      gap = true;
      received = false;
      note = "Trade stream disconnected.";
      show();
    }
    wasOnline = online;
  });

  if (previewPending) {
    loadPreview(symbol, interval).then(({ bars, note: archiveNote }) => {
      if (!alive) return;
      previewPending = false;
      // The full endpoint may itself have returned a larger archive fallback.
      if (appliedId) return;
      if (bars.length) {
        acceptHistory(bars, true, true, true);
        if (archiveBase) note = archiveNote;
      }
      show();
    });
  }

  async function refresh(recovery = false) {
    const id = ++requestId;
    const before = version;
    const { bars, note: feedNote, archived } = await loadFeed(symbol, feed, recovery);
    if (!alive || id < appliedId) return;
    // An in-flight success can still seed the chart while a gap recovery waits.
    if (bars.length && (!archived || !hasFeedHistory)) {
      appliedId = id;
      acceptHistory(aggregate(bars, factor), archived, archived || received || before !== version,
        archived || recovery);
      if (!archived) hasFeedHistory = true;
    }
    if (id === requestId) {
      feedDone = true;
      feedAvailable = bars.length > 0 && !archived;
      if (!archived || archiveBase) note = received ? null : feedNote;
      const delay = isBackground() ? Math.max(BACKGROUND_MS, REFRESH_MS[feed]) : REFRESH_MS[feed];
      timer = setTimeout(refresh, delay);
    }
    show();
  }
  refresh();
  return () => { alive = false; clearTimeout(timer); unsubscribe(); };
}

export function useBars(symbol, interval, background = false) {
  const [result, setResult] = useState(null);
  const backgroundRef = useRef(background);
  backgroundRef.current = background;
  useEffect(() => subscribeBars(symbol, interval, state => setResult({ symbol, interval, state }),
    () => backgroundRef.current), [symbol, interval]);
  return result?.symbol === symbol && result.interval === interval ? result.state : emptyBars;
}

function withTrade(quote, price) {
  const close = quote?.close;
  return { ...quote, price, change_pct: close > 0 ? (price / close - 1) * 100 : null };
}

// REST supplies the previous close and a fallback for quiet or disconnected
// feeds. The watchlist paints once per batch; alert checks receive every print.
const emptyQuotes = { quotes: {}, live: false, stale: false, note: null };
export function useQuotes(symbols, onUpdate) {
  const list = symbols.join(",");
  const [state, setState] = useState(emptyQuotes);
  useEffect(() => {
    const symbols = list.split(",").filter(Boolean);
    let alive = true, timer, version = 0, generation = 0, online = false, received = false;
    let quotes = {};
    const latest = new Map();
    const publish = (next, ticks) => {
      setState(next);
      onUpdate?.(next, ticks);
    };
    publish(emptyQuotes);
    const unsubscribe = subscribeMarketTicks(symbols, ticks => {
      const next = { ...quotes };
      const priceUpdates = [];
      for (const tick of ticks) {
        if (tick.updatesPrice === false) continue;
        if (tick.time < (latest.get(tick.symbol)?.time ?? 0)) continue;
        latest.set(tick.symbol, { ...tick, version: ++version, generation });
        next[tick.symbol] = withTrade(next[tick.symbol], tick.price);
        priceUpdates.push(tick);
      }
      if (!priceUpdates.length) return;
      received = online;
      quotes = next;
      publish({ quotes, live: true, stale: false, note: null }, priceUpdates);
    }, connected => {
      online = connected;
      if (!connected) generation++;
      if (!connected && received) {
        received = false;
        publish({ quotes, live: true, stale: true, note: "Trade stream disconnected." });
      }
    });

    const sample = () => Object.fromEntries(symbols.map(s => {
      const days = getBars(s, "1D");
      return [s, withTrade({ close: days.at(-2).close }, days.at(-1).close)];
    }));
    async function refresh() {
      const before = version;
      let note;
      const requests = [];
      for (let i = 0; i < symbols.length; i += 20) {
        requests.push(api.marketQuotes(symbols.slice(i, i + 20)));
      }
      const responses = await Promise.allSettled(requests);
      if (!alive) return;
      let available = false;
      const next = { ...quotes };
      for (const response of responses) {
        if (response.status === "rejected") { note = response.reason.message; continue; }
        const data = response.value;
        note ||= data.note;
        for (const [symbol, quote] of Object.entries(data.quotes || {})) {
          const tick = latest.get(symbol);
          if (tick && ((online && tick.generation === generation) || tick.version > before)) {
            next[symbol] = withTrade({ ...quote, close: quote.close ?? next[symbol]?.close }, tick.price);
          } else if (quote.price != null) {
            next[symbol] = quote;
          }
          available ||= quote.price != null;
        }
      }
      quotes = next;
      const real = Object.keys(quotes).length > 0;
      publish({ quotes: real ? quotes : sample(), live: real,
        stale: real && !received && !available, note: available || received ? null : note });
      timer = setTimeout(refresh, pricesDownSince() ? QUOTES_DOWN_MS : 15000);
    }
    refresh();
    return () => { alive = false; clearTimeout(timer); unsubscribe(); };
  }, [list, onUpdate]);
  return state;
}

// App-owned broker positions. Never substituted with sample data. undefined until the first
// reply, null when the broker could not be read.
export function usePositions() {
  const [state, setState] = useState({ positions: undefined, note: null });
  useEffect(() => {
    let alive = true;
    const run = () => api.positions()
      .then(r => alive && setState(positionsState(r)))
      .catch(e => alive && setState({ positions: null, note: e.message }));
    run();
    const id = setInterval(run, 30000);
    return () => { alive = false; clearInterval(id); };
  }, []);
  return state;
}
