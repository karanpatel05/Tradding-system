import assert from "node:assert/strict";
import test from "node:test";
import { backtestTradeStats } from "./backtestTradeStats.js";

test("closed trade statistics preserve net trade precision and count breakevens", () => {
  const stats = backtestTradeStats([2.000002, -1.000001, 0, 4.000004].map(pnl => ({ pnl })));
  assert.deepEqual(stats, {
    wins: 2, losses: 1, breakeven: 1, winningStreak: 1, losingStreak: 1, best: 4.000004, worst: -1.000001,
    profitFactor: 6, averageTrade: 1.25000125, averageWin: 3.000003, averageLoss: -1.000001,
  });
});

test("profits, losses, flat trades and empty histories have distinct outcomes", () => {
  const empty = backtestTradeStats([]);
  assert.equal(empty.best, null);
  assert.equal(empty.worst, null);
  assert.equal(empty.averageTrade, null);
  assert.equal(backtestTradeStats([{ pnl: 3 }]).profitFactor, null);
  assert.equal(backtestTradeStats([{ pnl: -2 }]).profitFactor, 0);
  const flat = backtestTradeStats([{ pnl: 0 }]);
  assert.equal(flat.averageTrade, 0);
  assert.equal(flat.averageWin, null);
  assert.equal(flat.profitFactor, null);
  assert.equal(flat.winningStreak, 0);
  assert.equal(flat.losingStreak, 0);
});
