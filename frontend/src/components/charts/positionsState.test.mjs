import assert from "node:assert/strict";
import test from "node:test";

import { positionsMessage, positionsState } from "./positionsState.js";

const text = (reply) => { const s = positionsState(reply); return positionsMessage(s.positions, s.note); };

test("a failed read never looks like no positions", () => {
  assert.equal(text({ positions: null, note: "Alpaca not connected." }), "Positions unavailable, check Alpaca: Alpaca not connected.");
  assert.equal(text({ positions: null }), "Positions unavailable, check Alpaca.");
  // An older server: an empty list with a note.
  assert.equal(text({ positions: [], note: "Position feed temporarily unavailable." }), "Positions unavailable, check Alpaca: Position feed temporarily unavailable.");
  for (const odd of [null, undefined, {}, { positions: "x" }]) assert.equal(text(odd), "Positions unavailable, check Alpaca.");
});

test("before the first reply it is loading, not unavailable", () => {
  assert.equal(positionsMessage(undefined, null), "Loading positions…");
});

test("a successful read: none, or the rows", () => {
  assert.equal(text({ positions: [], note: null }), "No open positions.");
  const rows = [{ symbol: "QQQ" }];
  assert.deepEqual(positionsState({ positions: rows, note: null }), { positions: rows, note: null });
  assert.equal(positionsMessage(rows, null), null);
});

test("a position left out because the records and the account differ is always mentioned", () => {
  const note = "Not shown, because the app's records and the Alpaca account differ: QQQ (app +2, account +0). Check Alpaca.";
  const rows = [{ symbol: "SPY" }];
  assert.deepEqual(positionsState({ positions: rows, note }), { positions: rows, note });
  // It was the only one: neither "none" nor "unavailable".
  assert.deepEqual(positionsState({ positions: [], note }), { positions: [], note });
  assert.equal(text({ positions: [], note }), note);
});
