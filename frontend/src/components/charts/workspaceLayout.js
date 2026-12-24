import { intervals, symbols } from "./chartData.js";
import { SYMBOL_PATTERN } from "./controls/catalog.js";

const currentLayoutVersion = 3;
// Default panes: QQQ and XSP side by side (the user, ADR-0028), each with its strategy's P&L.
const paneSymbols = ["QQQ", "XSP", "SPY", "IWM", "AAPL", "NVDA", "TSLA", "MSFT"];

function defaultStudies() {
  return [{ id: "volume", type: "Volume", visible: true }];
}

// These fixed IDs were assigned by the old workspace. Studies added through
// the indicator library have their own IDs, even with the same display settings.
const previousDefaults = [
  { id: "fast", type: "EMA", period: 9, color: "#f5b84a", visible: true, source: "close", width: 1.5, markers: true },
  { id: "slow", type: "EMA", period: 15, color: "#7aa2ff", visible: true, source: "close", width: 1.5, markers: true },
  { id: "vwap", type: "VWAP", color: "#9aa7b6", visible: true, width: 1.5 },
  { id: "volume", type: "Volume", visible: true },
  { id: "rsi", type: "RSI", period: 14, color: "#b58cff", visible: true, width: 1.5 },
];
const laterStyleFields = new Set(["source", "width", "markers"]);

function matchesPreviousDefault(study, index) {
  const original = previousDefaults[index];
  if (!study || Object.keys(study).some(key => !Object.hasOwn(original, key))) return false;
  return Object.entries(original).every(([key, value]) =>
    study[key] === value || (!Object.hasOwn(study, key) && laterStyleFields.has(key)));
}

// Older layouts can omit newer fields. Any saved setting differing from the
// built-in layout, including a drawing or preset, is evidence of customization.
function matchesDefaults(saved, defaults) {
  if (saved === defaults) return true;
  if (!saved || !defaults || typeof saved !== "object" || typeof defaults !== "object") return false;
  if (Array.isArray(saved) !== Array.isArray(defaults)) return false;
  if (Array.isArray(saved) && saved.length !== defaults.length) return false;
  return Object.keys(saved).every(key => Object.hasOwn(defaults, key) && matchesDefaults(saved[key], defaults[key]));
}

export function restoreWorkspace(layout, defaultSettings) {
  const defaults = {
    count: 2, active: 0, side: false, bottom: false, rsiAdded: true, layoutVersion: currentLayoutVersion,
    settings: defaultSettings, favIntervals: ["1m", "5m", "15m"], watchlist: symbols,
    recent: [], favoriteTools: [], lastTool: "Trend line",
    panes: paneSymbols.map((symbol, i) => ({ symbol, interval: i === 3 ? "15m" : "5m",
      studies: defaultStudies(), group: "" })),
  };
  if (![1, 2, 4, 8].includes(layout?.count) || !Array.isArray(layout.panes) ||
      layout.panes.length !== paneSymbols.length || !layout.panes[layout.active] ||
      !layout.panes.every(p => p && SYMBOL_PATTERN.test(p.symbol) && Object.hasOwn(intervals, p.interval) &&
        Array.isArray(p.studies))) return defaults;

  let { panes } = layout;
  let side = layout.side ?? layout.watch ?? true;
  let bottom = layout.bottom ?? true;
  if ((layout.layoutVersion ?? 0) < currentLayoutVersion) {
    const stockStudies = panes.map(({ studies }) => {
      // A four-study layout saved after the RSI rollout represents a removal.
      const oldLength = studies.length === previousDefaults.length || (!layout.rsiAdded && studies.length === 4);
      return oldLength && studies.every(matchesPreviousDefault);
    });
    panes = panes.map((pane, i) => stockStudies[i] ? { ...pane, studies: defaultStudies() } : pane);
    // Compare with the stock layout of that era (one QQQ pane, the second pane QQQ 15m).
    const v2Stock = { ...defaults, count: 1, panes: defaults.panes.map((pane, i) =>
      i === 1 ? { ...pane, symbol: "QQQ", interval: "15m" } : pane) };
    if (stockStudies.every(Boolean) && side && bottom && matchesDefaults({ ...layout, panes },
      { ...v2Stock, side: true, bottom: true, watch: true, rsiAdded: layout.rsiAdded })) {
      side = false;
      bottom = false;
    }
  }
  // v3 (ADR-0028): a layout still on the stock single QQQ pane (its hidden second pane the
  // stock QQQ too) opens as QQQ + XSP once. A chosen pane count or second symbol stays.
  let count = layout.count;
  if ((layout.layoutVersion ?? 0) < 3 && count === 1 && panes[1]?.symbol === "QQQ") {
    panes = panes.map((pane, i) => i === 1 ? { ...pane, symbol: "XSP" } : pane);
    count = 2;
  }
  const watchlist = Array.isArray(layout.watchlist) ? layout.watchlist.filter(x => SYMBOL_PATTERN.test(x)) : symbols;
  return { ...defaults, ...layout, layoutVersion: Math.max(currentLayoutVersion, layout.layoutVersion || 0),
    rsiAdded: true, side, bottom, count, panes, watchlist, settings: { ...defaultSettings, ...layout.settings } };
}
