import { createCachedResource } from "./components/strategyCache.js";
import { signalUnauthorized } from "./session.js";

// Vite dev server (port 5173) must reach the API on :8000; a production build is
// served by the backend itself (packaged desktop app), so it's same-origin ("").
// `import.meta.env.DEV` is statically replaced at build time, so the dev URL is
// dead-code-eliminated from the bundle.
const API_BASE = import.meta.env?.DEV ? "http://localhost:8000" : "";

// Shared by Overview and Strategies; any write marks it stale (see strategyCache.js).
const strategiesCache = createCachedResource(() => request("/api/strategies"));

// Writes mark the cached summary stale before and after they land, so a read
// that raced the write is never kept as fresh.
async function request(path, options = {}) {
  const write = options.method && options.method !== "GET";
  if (!write) return send(path, options);
  strategiesCache.invalidate();
  try {
    return await send(path, options);
  } finally {
    strategiesCache.invalidate();
  }
}

async function send(path, options) {
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail;
    try {
      detail = (await res.json()).detail;
    } catch {
      detail = res.statusText;
    }
    const message = typeof detail === "string" ? detail
      : Array.isArray(detail) && detail.length ? detail.map((d) => d?.msg).filter(Boolean).join("; ") : "";
    const err = new Error(message || "Request failed");
    err.status = res.status;
    if (res.status === 429 || res.status === 503) err.retryAfter = Number(res.headers.get("Retry-After"));
    // A missing or expired app session: show the login screen (not for the login
    // call itself, whose 401 means a wrong password).
    if (res.status === 401 && !path.startsWith("/api/session")) signalUnauthorized("session");
    throw err;
  }
  if (res.status === 204) return null;
  return res.json();
}

export const api = {
  base: API_BASE,
  // Tastytrade market-data connection status.
  authStatus: () => request("/api/auth/status"),
  // Strategy P&L overlay for a chart symbol (ADR-0028): {symbol, as_of, strategies: [...]}.
  chartOverlay: (symbol) => request(`/api/chart/strategy-overlay?symbol=${encodeURIComponent(symbol)}`),
  connect: () => request("/api/auth/connect", { method: "POST" }),
  disconnect: () => request("/api/auth/disconnect", { method: "POST" }),
  // Read-only API status (credentials live in backend/.env; never sent from the UI).
  ttStatus: (probe) => request(`/api/auth/tastytrade${probe ? "?probe=1" : ""}`),
  alpacaStatus: (probe) => request(`/api/auth/alpaca${probe ? "?probe=1" : ""}`),
  health: () => request("/health"),
  // App login (ADR-0023): the session is an HttpOnly cookie the page never reads.
  session: () => request("/api/session"),
  login: (password) => request("/api/session/login", { method: "POST", body: JSON.stringify({ password }) }),
  logout: () => request("/api/session/logout", { method: "POST" }),
  // Account mode, broker, live keys and the trader state (live-mode spec §6; logged in).
  systemStatus: () => request("/api/system/status"),
  // Order routing (ENABLE_LIVE_ORDERS) state: GET /api/system/status carries
  // live_orders_enabled; older servers only have it on /health (which ADR-0023 trims).
  // Only a server without the route (404, before #175) falls back to /health; any other
  // failure (a 401 for an expired login, a 500) is thrown, and the caller shows unknown.
  orderRouting: async () => {
    try {
      return await request("/api/system/status");
    } catch (e) {
      if (e?.status !== 404) throw e;
    }
    return request("/health");
  },
  // Master ENABLE_LIVE_ORDERS gate. Confirmation UX lives in the frontend;
  // the endpoint takes a plain boolean.
  setLiveOrders: (enabled) =>
    request("/api/system/live-orders", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),

  // Research backtests side by side (the Backtests tab). Read-only.
  strategyComparison: () => request("/api/research/strategy-comparison"),
  account: () => request("/api/account"),
  marketStatus: () => request("/api/market/status"),
  marketOverview: () => request("/api/market/overview"),
  marketBars: (symbol, interval, recover = false) =>
    request(`/api/market/bars?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}${recover ? "&recover=true" : ""}`),
  marketBarsPreview: (symbol, interval) =>
    request(`/api/market/bars/preview?${new URLSearchParams({ symbol, interval })}`),
  savedMinutes: (symbol, day) =>
    request(`/api/market/minutes?${new URLSearchParams(day ? { symbol, day } : { symbol })}`),
  marketQuotes: (symbols) =>
    request(`/api/market/quotes?symbols=${encodeURIComponent(symbols.join(","))}`),
  positions: () => request("/api/positions"),
  kill: () => request("/api/kill", { method: "POST" }),

  allocation: () => request("/api/allocation"),
  saveAllocation: (allocations) =>
    request("/api/allocation", { method: "PUT", body: JSON.stringify({ allocations }) }),

  strategies: () => request("/api/strategies"),
  strategiesCache,
  liveStrategyPositions: (signal, key) =>
    request(`/api/strategies/live-positions${key ? `?strategy=${encodeURIComponent(key)}` : ""}`, { signal, cache: "no-store" }),
  // One summary per strategy keyed by strategy key, with controls, sizing, session and holdings.
  strategyDirectory: () => request("/api/strategies/directory"),
  // Recorded paper results and historical backtests, kept apart ("paper" | "backtests" | both).
  strategyPerformance: (key, part) => request(`/api/strategies/${key}/performance${part ? `/${part}` : ""}`),
  strategy: (key) => request(`/api/strategies/${key}`),
  activate: (key) => request(`/api/strategies/${key}/activate`, { method: "POST" }),
  stop: (key) => request(`/api/strategies/${key}/stop`, { method: "POST" }),
  allocate: (key, amount) =>
    request(`/api/strategies/${key}/allocation`, {
      method: "PUT",
      body: JSON.stringify({ amount }),
    }),
  // Live caps (ADR-0025): read, change with a real-money confirm, history.
  cap: (key) => request(`/api/strategies/${key}/cap`),
  setCap: (key, cap, expectedCap) =>
    request(`/api/strategies/${key}/cap`, {
      method: "PUT",
      body: JSON.stringify({ cap, expected_cap: expectedCap, confirm_real_money: true }),
    }),
  capHistory: (key) => request(`/api/strategies/${key}/cap/history`),
  // Multi-position crossover: set the live trade-direction mode (long/short/both).
  setDirection: (key, direction) =>
    request(`/api/strategies/${key}/direction`, {
      method: "PUT",
      body: JSON.stringify({ direction }),
    }),
  // All open positions for a (multi-position) strategy, and the live risk snapshot.
  strategyPositions: (key) => request(`/api/strategies/${key}/positions`),
  risk: (key) => request(`/api/strategies/${key}/risk`),
  backtest: (key, cfg = {}) => {
    const q = new URLSearchParams();
    Object.entries(cfg).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, v);
    });
    const qs = q.toString();
    return request(`/api/strategies/${key}/backtest${qs ? `?${qs}` : ""}`);
  },
  // The last persisted backtest result (reloads after a page/server restart).
  backtestLast: (key) => request(`/api/strategies/${key}/backtest/last`),
  backtestReports: (key) => request(`/api/strategies/${key}/backtest/reports`),
  backtestReport: (key, id) => request(`/api/strategies/${key}/backtest/reports/${encodeURIComponent(id)}`),
  // Per-day trade detail of a daily backtest (strikes, entry/exit prices, costs).
  backtestReportTrades: (key, id) => request(`/api/strategies/${key}/backtest/reports/${encodeURIComponent(id)}/trades`),
  strategyRecord: (key) => request(`/api/strategies/${key}/record`),
  // Per-day session ledger (options strategies); 404 for strategies without one.
  strategySessions: (key) => request(`/api/strategies/${key}/sessions`),
  // Today's app orders across strategies (BACKEND, after 12-24): 404 until it exists.
  ordersToday: () => request("/api/orders/today"),
  // Realized P&L by year, month and day (New York dates) for one strategy.
  strategyPnl: (key, year) => request(`/api/strategies/${key}/pnl${year ? `?year=${year}` : ""}`),
  // Live detail/metrics for the strategy's open position (TP/SL/fill/live price).
  position: (key) => request(`/api/strategies/${key}/position`),
  // Streaming backtest: reads NDJSON progress lines, calls onProgress({scanned,
  // total, symbol}) as the universe is scanned, and resolves with the final result.
  backtestStream: async (key, cfg = {}, onProgress) => {
    const q = new URLSearchParams();
    Object.entries(cfg).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, v);
    });
    const qs = q.toString();
    const res = await fetch(`${API_BASE}/api/strategies/${key}/backtest/stream${qs ? `?${qs}` : ""}`, {
      credentials: "include",
      headers: { "Content-Type": "application/json" },
    });
    if (!res.ok || !res.body) {
      let detail;
      try { detail = (await res.json()).detail; } catch { detail = res.statusText; }
      const err = new Error(typeof detail === "string" ? detail : "Backtest failed");
      err.status = res.status;
      throw err;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let result = null;
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        const msg = JSON.parse(line);
        if (msg.type === "progress") onProgress?.(msg);
        else if (msg.type === "result") result = msg.result;
        else if (msg.type === "error") throw new Error(msg.detail || "Backtest failed");
      }
    }
    return result;
  },

  calendar: (start, end) => {
    const q = new URLSearchParams();
    if (start) q.set("start", start);
    if (end) q.set("end", end);
    return request(`/api/journal/calendar?${q.toString()}`);
  },
  dayDetail: (day) => request(`/api/journal/day/${day}`),
  logs: (limit = 100) => request(`/api/logs?limit=${limit}`),
};

export function wsUrl() {
  // Packaged build uses VITE_API_BASE="" (same-origin) -> derive from the page.
  if (!API_BASE) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    return `${proto}://${location.host}/ws`;
  }
  return API_BASE.replace(/^http/, "ws") + "/ws";
}
