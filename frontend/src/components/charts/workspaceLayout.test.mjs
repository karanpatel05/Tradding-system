import assert from "node:assert/strict";
import test from "node:test";
import { newStudy } from "./chartData.js";
import { restoreWorkspace } from "./workspaceLayout.js";

const settings = { grid: true, type: "Candles", crossMarkers: true };
const volume = [{ id: "volume", type: "Volume", visible: true }];
const oldStudies = [
  { id: "fast", type: "EMA", period: 9, color: "#f5b84a", source: "close", width: 1.5, markers: true, visible: true },
  { id: "slow", type: "EMA", period: 15, color: "#7aa2ff", source: "close", width: 1.5, markers: true, visible: true },
  { id: "vwap", type: "VWAP", color: "#9aa7b6", width: 1.5, visible: true },
  ...volume,
  { id: "rsi", type: "RSI", period: 14, color: "#b58cff", width: 1.5, visible: true },
];
const restore = saved => restoreWorkspace(saved, settings);
function legacy() {
  // The previous build wrote this layout on first mount without any user action.
  return {
    count: 1, active: 0, side: true, bottom: true, rsiAdded: true, settings: { ...settings },
    favIntervals: ["1m", "5m", "15m"], watchlist: ["QQQ", "SPY", "IWM", "NVDA", "AAPL", "TSLA", "MSFT", "AMZN"],
    recent: [], favoriteTools: [], lastTool: "Trend line",
    panes: ["QQQ", "QQQ", "SPY", "IWM", "AAPL", "NVDA", "TSLA", "MSFT"].map((symbol, i) => ({
      symbol, interval: ["5m", "15m", "5m", "15m"][i] || "5m", group: "", studies: structuredClone(oldStudies),
    })),
  };
}

test("fresh and uncustomized saved charts start with just volume and collapsed panels", () => {
  for (const input of [null, legacy()]) {
    const chart = restore(input);
    assert.equal(chart.panes.length, 8);
    for (const pane of chart.panes) assert.deepEqual(pane.studies, volume);
    assert.deepEqual([chart.side, chart.bottom], [false, false]);
    assert.equal(chart.panes[0].symbol, "QQQ");
    assert.equal(chart.panes[0].interval, "5m");
    // ADR-0028: QQQ and XSP side by side by default.
    assert.equal(chart.panes[1].symbol, "XSP");
    assert.equal(chart.count, 2);
  }
});

test("v3: the stock single-QQQ layout opens as QQQ + XSP once; a chosen count or symbol stays", () => {
  const stock = restore(legacy());
  assert.deepEqual([stock.count, stock.panes[1].symbol], [2, "XSP"]);
  assert.equal(stock.layoutVersion, 3);
  const back = restore({ ...stock, count: 1 });   // the user goes back to one pane: it stays
  assert.equal(back.count, 1);
  const twoPanes = restore({ ...legacy(), count: 2 });
  assert.deepEqual([twoPanes.count, twoPanes.panes[1].symbol], [2, "QQQ"]);
  const chosen = legacy(); chosen.panes[1].symbol = "IWM";
  assert.deepEqual([restore(chosen).count, restore(chosen).panes[1].symbol], [1, "IWM"]);
});

test("older built-in study settings migrate, including the layout saved before RSI existed", () => {
  for (const hasRsi of [true, false]) {
    const chart = legacy();
    if (!hasRsi) delete chart.rsiAdded;
    delete chart.settings;
    for (const pane of chart.panes) {
      if (!hasRsi) pane.studies.pop();
      pane.studies = pane.studies.map(({ width, markers, source, ...old }) => old);
    }
    const restored = restore(chart);
    assert.deepEqual(restored.panes.map(p => p.studies), chart.panes.map(() => volume));
    assert.deepEqual([restored.side, restored.bottom], [false, false]);
  }
});

test("edited studies, removals, library indicators and saved presets survive apart from untouched panes", () => {
  const chart = legacy();
  chart.panes[1].studies[0].visible = false;
  chart.panes[2].studies[0].width = 3;
  chart.panes[3].studies[0].period = 20;
  chart.panes[4].studies.pop(); // RSI removed after rollout
  chart.panes[5].studies = [];
  chart.panes[6].studies.push(newStudy("Bollinger Bands"));
  chart.panes[7].studies[4].id = newStudy("RSI").id;
  chart.preset = structuredClone(oldStudies);
  const migrated = restore(chart);
  assert.deepEqual(migrated.panes[0].studies, volume);
  // Studies survive; the v3 step only renames the stock hidden second pane to XSP.
  assert.deepEqual(migrated.panes.slice(1), chart.panes.slice(1).map((p, i) => i === 0 ? { ...p, symbol: "XSP" } : p));
  assert.deepEqual(migrated.preset, chart.preset);
  assert.deepEqual([migrated.side, migrated.bottom], [true, true]);
});

test("explicit panel combinations and customized layouts keep their panel state", () => {
  for (const [side, bottom] of [[true, false], [false, true], [false, false]]) {
    const restored = restore({ ...legacy(), side, bottom });
    assert.deepEqual([restored.side, restored.bottom], [side, bottom]);
  }
  for (const customize of [
    s => { s.settings.grid = false; },
    s => { s.count = 2; },
    s => { s.watchlist.pop(); },
    s => { s.panes[0].interval = "1m"; },
    s => { s.panes[2].drawings = { SPY: [{ id: "line" }] }; },
  ]) {
    const chart = legacy();
    customize(chart);
    const restored = restore(chart);
    assert.deepEqual([restored.side, restored.bottom], [true, true]);
    // The v3 QQQ + XSP step applies only to the stock single-QQQ pane count.
    const v3 = chart.count === 1 && chart.panes[1].symbol === "QQQ";
    assert.deepEqual(restored, {
      ...chart, layoutVersion: restored.layoutVersion, count: v3 ? 2 : chart.count,
      panes: chart.panes.map((p, i) => ({ ...p, studies: volume, ...(v3 && i === 1 ? { symbol: "XSP" } : {}) })),
    });
  }
});

test("persisted choices survive reopening, including a loaded preset that matches the old defaults", () => {
  const chart = restore(legacy());
  chart.side = true;
  chart.bottom = true;
  chart.panes[0].studies = structuredClone(oldStudies);
  chart.panes[1].studies = [];
  chart.panes[2].studies = [...volume, newStudy("RSI")];
  assert.deepEqual(restore(JSON.parse(JSON.stringify(chart))), chart);
});
