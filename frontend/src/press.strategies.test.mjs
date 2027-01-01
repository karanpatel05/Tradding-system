// Really presses the buttons of the Strategies page, against a made-up server.
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { installDom, press } from "./testDom.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const M = "qqq_credit_spread", E = "qqq_range_edge";
const NAME = { [M]: "QQQ First-Hour Credit Spread", [E]: "QQQ range-edge spread $1" };
const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));

function server() {
  const s = { on: { [M]: true, [E]: false }, list: "ok", start: "ok", stop: "ok", calls: [], month: 0, days: [], reads: 0 };
  const row = (key) => ({ key, name: NAME[key], ready: true, universe: ["QQQ"], category: "Options", running: s.on[key], status: s.on[key] ? "scanning" : "stopped",
    controls: { state: s.on[key] ? "running" : "paused", label: s.on[key] ? "Running" : "Paused", running: s.on[key], can_start: !s.on[key], can_pause: s.on[key] },
    holdings: { available: true, open_legs: 0, pending_settlement: false }, session: { phase: "idle", realized_pnl: 0 }, month_pnl: key === M ? s.month : 0, year_pnl: key === M ? s.month : 0 });
  const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  s.fetch = async (url, options = {}) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, "").split("?")[0];
    if (options.method === "POST") {
      s.calls.push(path.replace("/api/strategies/", ""));
      const [key, what] = path.split("/").slice(-2);
      if (what === "activate") { s.on[key] = true; return s.start === "hangs" ? new Promise(() => {}) : json({ key, status: "scanning", running: true }); }
      if (s.stop === "unsaved") return json({ detail: "New orders are held, but the pause could not be saved: press Pause again." }, 503);
      s.on[key] = false;
      return json({ key, status: "stopped", entry: { order_may_fill: false, text: "No entry order is working. No spread is held." } });
    }
    if (path === "/api/strategies") return s.list === "hangs" ? new Promise(() => {}) : s.list === "fails" ? json({ detail: "made-up failure" }, 500) : json({ strategies: [row(M), row(E)], session_date: "2027-01-05", notices: [] });
    if (path === "/api/system/status") return json({ mode: "live", trader: true });
    if (path === "/api/journal/calendar") { s.reads += 1; return json({ days: s.days }); }
    if (path === "/api/research/strategy-comparison") return json({ status: "not_published" });
    return json({ detail: "not here" }, 404);
  };
  return s;
}

test("pressing Pause on the Strategies page", async (t) => {
  const vite = await createServer({ root, logLevel: "error", appType: "custom", server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true, include: [] } });
  const realFetch = globalThis.fetch;
  const doc = installDom();
  let closeLast = async () => {};
  try {
    const React = (await import("react")).default;
    const { createRoot } = (await import("react-dom/client")).default;
    const { act } = React;
    const { api } = await vite.ssrLoadModule("/src/api.js");
    const { default: Tab } = await vite.ssrLoadModule("/src/components/StrategiesTab.jsx");
    const { readNotices, dropNotice } = await vite.ssrLoadModule("/src/components/pauseNotice.js");

    // A failed check must not leave its page and its timers behind.
    let page = null;
    closeLast = async () => { const last = page; page = null; if (last) await act(async () => last.unmount()); };
    const open = async (s) => {
      await closeLast();
      globalThis.fetch = s.fetch;
      api.strategiesCache.clear();
      for (const key of Object.keys(readNotices())) dropNotice(key);
      const box = doc.body.appendChild(doc.createElement("div"));
      page = createRoot(box);
      await act(async () => { page.render(React.createElement(Tab, {})); await tick(20); });
      const byClass = (el, name) => el.all((n) => ` ${n.getAttribute("class") || n.className || ""} `.includes(` ${name} `));
      const p = {
        row: () => byClass(box, "op-run")[0],
        card: (key) => byClass(box, "sr-card").find((c) => c.textContent.includes(NAME[key])),
        buttons: (el) => el.all((n) => n.localName === "button"),
        button: (el, text) => p.buttons(el).filter((b) => b.textContent.trim() === text),
        press: async (b, ms = 20) => { let did; await act(async () => { did = press(b); await tick(ms); }); return did; },
        wait: (ms) => act(() => tick(ms)),
      };
      return p;
    };
    const rowPause = (p, key) => p.buttons(p.row()).find((b) => b.getAttribute("aria-label") === `Pause ${NAME[key]}`);
    // The question's own Pause comes after the button that asked it.
    const confirm = (p, el) => p.button(el, "Pause").at(-1);

    await t.test("in the row: ask, confirm, answer", async () => {
      const s = server(), p = await open(s);
      await p.press(rowPause(p, M));
      assert.deepEqual(s.calls, [], "the first press only asks");
      await p.press(confirm(p, p.row()));
      assert.deepEqual(s.calls, [`${M}/stop`]);
      assert.match(p.row().textContent, /Paused\. No entry order is working/);
      assert.equal(p.button(p.row(), "Pause").length, 0);
    });

    await t.test("an open Pause question never becomes Turn on", async () => {
      const s = server(), p = await open(s);
      await p.press(p.button(p.card(M), "Pause")[0]);
      assert.match(p.card(M).textContent, /Stops new trades/);
      await p.press(rowPause(p, M));
      await p.press(confirm(p, p.row()));
      assert.deepEqual(s.calls, [`${M}/stop`]);
      assert.doesNotMatch(p.card(M).textContent, /Turn on|Real money|Stops new trades/, "the card's question is closed");
      // Started again on another device: the old question doesn't come back either.
      s.on[M] = true;
      await act(async () => { await api.strategiesCache.load({ force: true }); await tick(5); });
      assert.doesNotMatch(p.card(M).textContent, /Turn on|Stops new trades/);
    });

    await t.test("an open Turn on question never becomes Pause", async () => {
      const s = server(), p = await open(s);
      const sw = (key) => p.buttons(p.card(key)).find((b) => b.getAttribute("role") === "switch");
      await p.press(sw(E));
      assert.match(p.card(E).textContent, /Real money: this will turn on/);
      s.on[E] = true;
      await act(async () => { await api.strategiesCache.load({ force: true }); await tick(5); });
      assert.doesNotMatch(p.card(E).textContent, /Real money|Stops new trades/);
      assert.deepEqual(s.calls, []);
    });

    await t.test("the list fails: Pause is offered for each strategy, and works", async () => {
      const s = server(), p = await open(Object.assign(s, { list: "fails" }));
      assert.match(p.row().textContent, /can't tell right now which strategies are on/);
      assert.equal(p.button(p.row(), "Pause").length, 3);
      assert.doesNotMatch(p.row().textContent, /No strategy is on|Turn on/);
      await p.press(rowPause(p, E));
      await p.press(confirm(p, p.row().all((n) => n.localName === "li")[1]));
      assert.deepEqual(s.calls, [`${E}/stop`]);
      assert.match(p.row().textContent, /Paused\. No entry order is working/);
    });

    await t.test("the list never answers: Pause is there after 3 seconds, and works", async () => {
      const s = server(), p = await open(Object.assign(s, { list: "hangs" }));
      assert.match(p.row().textContent, /Reading your strategies/);
      await p.wait(3100);
      await p.press(rowPause(p, M));
      await p.press(confirm(p, p.row().all((n) => n.localName === "li")[0]));
      assert.deepEqual(s.calls, [`${M}/stop`]);
      assert.match(p.row().textContent, /Paused\. No entry order is working/);
    });

    await t.test("a start without an answer doesn't lock Pause", async () => {
      const s = server(), p = await open(Object.assign(s, { start: "hangs" }));
      await p.press(p.buttons(p.card(E)).find((b) => b.getAttribute("role") === "switch"));
      await p.press(p.button(p.card(E), "Turn on (real money)")[0]);
      await act(async () => { await api.strategiesCache.load({ force: true }); await tick(5); });
      assert.doesNotMatch(p.card(E).textContent, /Pausing/, "no pause was sent");
      assert.equal(p.button(p.card(E), "Pause")[0].disabled, false);
      await p.press(rowPause(p, E));
      await p.press(confirm(p, p.row().all((n) => n.localName === "li")[1]));
      assert.deepEqual(s.calls, [`${E}/activate`, `${E}/stop`]);
      assert.match(p.row().textContent, /Paused\. No entry order is working/);
    });

    await t.test("a pause that wasn't saved stays offered; a list that can't be refreshed says so", async () => {
      const s = server(), p = await open(Object.assign(s, { stop: "unsaved" }));
      await p.press(rowPause(p, M));
      await p.press(confirm(p, p.row()));
      assert.match(p.row().textContent, /Pause not saved.*press Pause again/);
      assert.equal(rowPause(p, M).disabled, false);
      s.list = "fails";
      await act(async () => { await api.strategiesCache.load({ force: true }).catch(() => {}); await tick(5); });
      assert.match(p.row().textContent, /may be out of date/, "also when another part of the page asked");
    });
    await t.test("a result corrected overnight is read again, an unchanged list reads nothing", async () => {
      const day = (pnl, status) => [{ date: "2027-01-04", realized_pnl: pnl, open_count: 0, closed_count: 2, by_strategy: [{ key: M, pnl, status }], ...(status === "provisional" ? { pnl_status: status } : {}) }];
      const s = Object.assign(server(), { month: -60.08, days: day(-60.08, "provisional") }), p = await open(s);
      const account = () => p.row().parentNode.childNodes.find((n) => ` ${n.getAttribute?.("class") || n.className || ""}`.includes("op-account")).textContent;
      const list = () => act(async () => { await api.strategiesCache.load({ force: true }); await tick(20); });
      assert.match(account(), /−\$60\.08.*provisional/);
      const before = s.reads;
      await list();
      assert.equal(s.reads, before);
      Object.assign(s, { month: -99.08, days: day(-99.08, "settled") });
      await list();
      assert.equal(s.reads, before + 1);
      assert.match(account(), /−\$99\.08/);
      assert.doesNotMatch(account(), /60\.08|provisional/);
    });
  } finally {
    await closeLast();
    globalThis.fetch = realFetch;
    await vite.close();
  }
});
