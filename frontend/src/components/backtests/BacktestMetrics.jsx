import { signedUsd, tone, usd } from "../strategyUi.jsx";
import "./replayReport.css";
import "./researchReport.css";

const signedPercent = (value) => value == null ? "—"
  : `${value < 0 ? "−" : value > 0 ? "+" : ""}${Math.abs(value).toFixed(2)}%`;

export default function BacktestMetrics({ report, overview = false }) {
  const { summary, performance, costs } = report;
  const partial = Boolean(report.unresolved_dates?.length);
  return (
    <dl className={performance ? "replay-metrics account-metrics" : "replay-metrics"}>
      {performance && <>
        <div><dt>Initial equity</dt><dd>{usd(performance.initial_equity)}</dd></div>
        <div><dt>Ending equity</dt><dd>{usd(performance.ending_equity)}</dd></div>
        <div><dt>Total return</dt><dd className={tone(performance.total_return_pct)}>{signedPercent(performance.total_return_pct)}</dd></div>
      </>}
      {!overview && costs && <>
        <div><dt>{partial ? "Gross P&L on closed trades" : "Gross P&L"}</dt><dd className={tone(costs.gross_pnl)}>{signedUsd(costs.gross_pnl)}</dd></div>
        <div><dt>{partial ? "Broker commissions on closed trades" : "Broker commissions"}</dt><dd>{usd(costs.commissions)}</dd></div>
        <div><dt>{partial ? "Estimated fees on closed trades" : "Estimated regulatory & clearing fees"}</dt><dd>{usd(costs.fees)}</dd></div>
      </>}
      <div><dt>{partial ? "Net P&L on closed trades" : "Net P&L"}</dt><dd className={tone(summary.total_pnl)}>{signedUsd(summary.total_pnl)}</dd></div>
      {!overview && performance?.ytd_year != null && (
        <div>
          <dt>YTD P&amp;L ({performance.ytd_year})</dt>
          <dd className={tone(performance.ytd_pnl)}>{signedUsd(performance.ytd_pnl)}</dd>
        </div>
      )}
      <div><dt>{partial ? "Win rate on closed trades" : "Win rate"}</dt><dd>{summary.win_rate_pct == null ? "—" : `${summary.win_rate_pct.toFixed(2)}%`}</dd></div>
      {overview
        ? <div><dt>Closed trades</dt><dd>{summary.trades}</dd></div>
        : <div><dt>Winning trades</dt><dd>{summary.wins} <small>of {summary.trades}</small></dd></div>}
      <div><dt>{performance ? "Max drawdown ($)" : "Max drawdown"}</dt><dd className={tone(partial ? null : summary.max_drawdown)}>{signedUsd(partial ? null : summary.max_drawdown)}</dd></div>
      {performance && <div><dt>Max drawdown (%)</dt><dd className={tone(performance.max_drawdown_pct)}>{signedPercent(performance.max_drawdown_pct)}</dd></div>}
    </dl>
  );
}
