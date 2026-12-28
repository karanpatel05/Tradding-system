import assert from "node:assert/strict";
import test from "node:test";

import { contractName, heldContracts, pairAdvice, parseContract, sideWord } from "./contracts.js";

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
  assert.deepEqual(pairAdvice([L, S]), { ok: true, text: "Close these two as one order." });
  assert.equal(pairAdvice([{ ...S, quantity: 3 }, { ...L, quantity: 3 }]).ok, true);
  const call = { ...L, symbol: "QQQ261228C00519000" }, later = { ...L, symbol: "QQQ261229P00519000" };
  for (const legs of [[S], [S, { ...L, quantity: 2 }], [{ ...S, quantity: 2 }, L], [S, L, L], [S, call], [S, later], [{ ...S, quantity: null }, { ...L, quantity: null }]]) {
    assert.match(pairAdvice(legs).text, /isn't a complete pair: a sold option may be without its protection/);
  }
  assert.match(pairAdvice([L]).text, /only bought options/);
  for (const none of [null, [], [{ symbol: "QQQ", side: "long", quantity: 100 }]]) assert.equal(pairAdvice(none), null);
});
