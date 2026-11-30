// The maximum run length is the same in oldest-first and newest-first trade order.
export function longestTradeStreaks(sessions) {
  let winningRun = 0;
  let losingRun = 0;
  let winningStreak = 0;
  let losingStreak = 0;
  for (const { pnl } of sessions) {
    winningRun = pnl > 0 ? winningRun + 1 : 0;
    losingRun = pnl < 0 ? losingRun + 1 : 0;
    winningStreak = Math.max(winningStreak, winningRun);
    losingStreak = Math.max(losingStreak, losingRun);
  }
  return { winningStreak, losingStreak };
}

export function backtestTradeStats(sessions) {
  let wins = 0;
  let losses = 0;
  let gainsMicros = 0;
  let lossMicros = 0;
  let best = null;
  let worst = null;
  for (const { pnl } of sessions) {
    const micros = Math.round(pnl * 1e6);
    if (micros > 0) {
      wins++;
      gainsMicros += micros;
    } else if (micros < 0) {
      losses++;
      lossMicros -= micros;
    }
    if (best === null || pnl > best) best = pnl;
    if (worst === null || pnl < worst) worst = pnl;
  }
  return {
    ...longestTradeStreaks(sessions),
    wins, losses, breakeven: sessions.length - wins - losses, best, worst,
    profitFactor: losses ? gainsMicros / lossMicros : null,
    averageTrade: sessions.length ? (gainsMicros - lossMicros) / (1e6 * sessions.length) : null,
    averageWin: wins ? gainsMicros / (1e6 * wins) : null,
    averageLoss: losses ? -lossMicros / (1e6 * losses) : null,
  };
}
