import { useMemo } from "react";
import { signedPercent, signedUsd, tone, usd } from "../strategyUi.jsx";
import { backtestTradeStats } from "./backtestTradeStats.js";
import "./replayReport.css";
import "./researchReport.css";

export default function BacktestMetrics({ report }) {
  const { summary, performance, costs } = report;
  const stats = useMemo(() => backtestTradeStats(report.sessions), [report.sessions]);
  const partial = Boolean(report.unresolved_dates?.length);
  return (
    <>
      <dl className={performance ? "replay-metrics account-metrics" : "replay-metrics"}>
        {performance && <>
          <div><dt>Initial equity</dt><dd>{usd(performance.initial_equity)}</dd></div>
          <div><dt>Ending equity</dt><dd>{usd(performance.ending_equity)}</dd></div>
          <div><dt>Total return</dt><dd className={tone(performance.total_return_pct)}>{signedPercent(performance.total_return_pct)}</dd></div>
        </>}
        {costs && <>
          <div><dt>{partial ? "Gross P&L on closed trades" : "Gross P&L"}</dt><dd className={tone(costs.gross_pnl)}>{signedUsd(costs.gross_pnl)}</dd></div>
          <div><dt>{partial ? "Broker commissions on closed trades" : "Broker commissions"}</dt><dd>{usd(costs.commissions)}</dd></div>
          <div><dt>{partial ? "Estimated fees on closed trades" : "Estimated regulatory & clearing fees"}</dt><dd>{usd(costs.fees)}</dd></div>
        </>}
        <div><dt>{partial ? "Net P&L on closed trades" : "Net P&L"}</dt><dd className={tone(summary.total_pnl)}>{signedUsd(summary.total_pnl)}</dd></div>
        {performance?.ytd_year != null && (
          <div>
            <dt>YTD P&amp;L ({performance.ytd_year})</dt>
            <dd className={tone(performance.ytd_pnl)}>{signedUsd(performance.ytd_pnl)}</dd>
          </div>
        )}
        <div><dt>{partial ? "Win rate on closed trades" : "Win rate"}</dt><dd>{summary.win_rate_pct == null ? "—" : `${summary.win_rate_pct.toFixed(2)}%`}</dd></div>
        <div><dt>Closed trades</dt><dd>{summary.trades}</dd></div>
        <div><dt>{performance ? "Max drawdown ($)" : "Max drawdown"}</dt><dd className={tone(partial ? null : summary.max_drawdown)}>{signedUsd(partial ? null : summary.max_drawdown)}</dd></div>
        {performance && <div><dt>Max drawdown (%)</dt><dd className={tone(performance.max_drawdown_pct)}>{signedPercent(performance.max_drawdown_pct)}</dd></div>}
      </dl>
      <h3 className="bt-trade-heading">Closed-trade statistics</h3>
      <dl className="replay-metrics account-metrics">
        <div><dt>Winning trades</dt><dd>{stats.wins} <small>of {summary.trades}</small></dd></div>
        <div><dt>Losing trades</dt><dd>{stats.losses}</dd></div>
        <div><dt>Breakeven trades</dt><dd>{stats.breakeven}</dd></div>
        <div><dt>Longest winning streak</dt><dd>{partial ? "—" : stats.winningStreak}</dd></div>
        <div><dt>Longest losing streak</dt><dd>{partial ? "—" : stats.losingStreak}</dd></div>
        <div><dt>Profit factor</dt><dd>{stats.profitFactor == null ? (stats.wins ? "No losses" : "—") : stats.profitFactor.toFixed(2)}</dd></div>
        <div><dt>Average net trade</dt><dd>{signedUsd(stats.averageTrade)}</dd></div>
        <div><dt>Average win</dt><dd>{signedUsd(stats.averageWin)}</dd></div>
        <div><dt>Average loss</dt><dd>{signedUsd(stats.averageLoss)}</dd></div>
        <div><dt>Best trade</dt><dd>{signedUsd(stats.best)}</dd></div>
        <div><dt>Worst trade</dt><dd>{signedUsd(stats.worst)}</dd></div>
      </dl>
    </>
  );
}
