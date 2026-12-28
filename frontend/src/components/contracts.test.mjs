import assert from "node:assert/strict";
import test from "node:test";

import { closeAdvice, contractName, heldContracts, pairAdvice, parseContract, sideWord } from "./contracts.js";

const S = { symbol: "QQQ261228P00520000", side: "short", quantity: 1 };
const L = { symbol: "QQQ   261228P00519500", side: "long", quantity: 1 };

test("a contract in words, with half strikes and padded symbols", () => {
  assert.equal(contractName(parseContract(S.symbol)), "QQQ 520 put");
  assert.deepEqual(parseContract(L.symbol), { root: "QQQ", strike: 519.5, right: "put", expiry: "Dec 28, 2026", symbol: "QQQ261228P00519500" });
  for (const bad of ["QQQ", "", null, "QQQ261328P00520000"]) assert.equal(parseContract(bad), null);
  assert.deepEqual([sideWord(S), sideWord(L), sideWord({ symbol: "QQQ", side: "long" })], ["Sold", "Bought", "Long"]);
});

test("what is held: the sold option first, with or without prices", () => {
  const held = heldContracts({ openLegs: 2, row: { positions: [L, { ...S, mark: null }] } });
  assert.deepEqual(held.lines.map((l) => [l.side, l.quantity, l.name, l.expiry, l.symbol]), [
    ["Sold", 1, "QQQ 520 put", "Dec 28, 2026", "QQQ261228P00520000"], ["Bought", 1, "QQQ 519.5 put", "Dec 28, 2026", "QQQ261228P00519500"]]);
  assert.equal(heldContracts({ openLegs: 1, row: { positions: [L] } }).lines.length, 1);
  assert.equal(heldContracts({ openLegs: 2, row: { positions: [{ ...S, quantity: null }] } }).lines[0].quantity, "?");
});

test("not knowing is said, and never looks like holding nothing", () => {
  for (const row of [undefined, null, {}, { positions: null }, { positions: [] }]) {
    assert.deepEqual(heldContracts({ openLegs: 2, row }), { unknown: true });
    assert.deepEqual(heldContracts({ openLegs: null, row }), { unknown: true });
  }
  assert.deepEqual(heldContracts({ openLegs: 0, row: { positions: null } }), { unknown: true }, "an entry is being placed");
  assert.deepEqual(heldContracts({ openLegs: 2, row: undefined, loading: true }), { loading: true });
  assert.equal(heldContracts({ openLegs: 0, row: { positions: [] } }), null);
  assert.equal(heldContracts({ openLegs: 0, row: undefined }), null);
});

test("only a complete pair is said to be closed as one order", () => {
  assert.deepEqual(pairAdvice([L, S]), { ok: true, text: "If Alpaca still shows both, close these two as one order." });
  assert.equal(pairAdvice([{ ...S, quantity: 3 }, { ...L, quantity: 3 }]).ok, true);
  const call = { ...L, symbol: "QQQ261228C00519000" }, later = { ...L, symbol: "QQQ261229P00519000" };
  for (const legs of [[S], [S, { ...L, quantity: 2 }], [{ ...S, quantity: 2 }, L], [S, L, L], [S, call], [S, later], [{ ...S, quantity: null }, { ...L, quantity: null }]]) {
    assert.match(pairAdvice(legs).text, /isn't a complete pair: a sold option may be without its protection/);
  }
  assert.match(pairAdvice([L]).text, /only bought options/);
  for (const none of [null, [], [{ symbol: "QQQ", side: "long", quantity: 100 }]]) assert.equal(pairAdvice(none), null);
});

test("a trade that is gone never stays on the card: held, then the list says 0", async () => {
  const { shownLive } = await loadLive();
  const read = { snapshot: { strategies: { qqq: { positions: [S, L] } } }, receivedAt: 1, error: false };
  const card = (openLegs, enabled) => heldContracts({ openLegs, row: shownLive(enabled, read).snapshot?.strategies?.qqq });
  assert.equal(card(2, true).advice.ok, true);
  assert.equal(card(0, false), null, "reading stopped: the old answer doesn't count");
  // The list can also be the older one, right after an entry: shown, but not as a trade to close.
  const early = card(0, true);
  assert.equal(early.lines.length, 2);
  assert.equal(early.advice.ok, false);
});

test("the advice to close needs the same count on both sides and a fresh answer", () => {
  for (const openLegs of [0, 1, 4, null, undefined]) assert.match(closeAdvice({ openLegs, legs: [S, L] }).text, /don't agree.*Check Alpaca before you close anything/);
  assert.equal(closeAdvice({ openLegs: 2, legs: [S, L] }).ok, true);
  assert.equal(closeAdvice({ openLegs: 2, legs: [S, L], stale: true }), null);
  assert.equal(closeAdvice({ openLegs: 0, legs: [] }), null);
});

test("contracts are read while a QQQ strategy is on or may hold something", async () => {
  const { mayHold } = await import("./rangeEdge.js");
  const s = (running, open_legs, state = "paused") => ({ key: "qqq_range_edge", controls: { running, state }, holdings: { open_legs } });
  assert.deepEqual([s(true, 0), s(false, 2), s(false, null), s(true, 0, "managing_exits"), s(false, 0)].map(mayHold), [true, true, true, true, false]);
  assert.equal(mayHold({ ...s(true, 2), key: "xsp_iron_fly" }), false);
});

async function loadLive() {
  const { createServer } = await import("vite");
  const vite = await createServer({ root: new URL("../..", import.meta.url).pathname, logLevel: "error", appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true, include: [] } });
  try {
    return await vite.ssrLoadModule("/src/components/LiveStrategyPositions.jsx");
  } finally {
    await vite.close();
  }
}
