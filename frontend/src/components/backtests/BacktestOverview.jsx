import { useMemo } from "react";
import { signedPercent, tone, usd } from "../strategyUi.jsx";
import BacktestMetrics from "./BacktestMetrics.jsx";
import BacktestPnlHistory from "./BacktestPnlHistory.jsx";
import { DailyReportDetails, ResearchFiles } from "./ResearchReport.jsx";
import { backtestPnlMonths, backtestPnlYears } from "./backtestPnlMonths.js";
import "./backtestOverview.css";

const dateFormat = new Intl.DateTimeFormat("en-US", {
  month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
});
const formatDate = (iso) => dateFormat.format(new Date(iso + "T12:00:00Z"));
// Match the report's Decimal rounding for annual totals that fall on a half cent.
const netAmount = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", roundingMode: "halfEven", signDisplay: "exceptZero",
});

export default function BacktestOverview({ report }) {
  const months = useMemo(() => backtestPnlMonths(report), [report]);
  const years = useMemo(() => backtestPnlYears(report, months), [report, months]);
  const firstYear = Number(report.start.slice(0, 4));
  const lastYear = Number(report.end.slice(0, 4));
  const initialEquity = report.performance?.initial_equity;
  return (
    <div className="bt-overview">
      <h2>Performance metrics</h2>
      <p className="sd-card-meta">
        Backtest from <time dateTime={report.start}>{formatDate(report.start)}</time> through{" "}
        <time dateTime={report.end}>{formatDate(report.end)}</time>, net of commissions and estimated fees.
      </p>
      <BacktestMetrics report={report} />
      <h3>Yearly P&amp;L</h3>
      <div className="table-scroll bt-yearly-scroll" role="region" aria-label="Yearly history" tabIndex={0}>
        <table className="table" aria-label="Yearly P&L">
          <thead>
            <tr>
              <th scope="col">Year</th>
              <th scope="col" className="num">Closed trades</th>
              <th scope="col" className="num">Net P&amp;L</th>
              <th scope="col" className="num">Win rate</th>
              <th scope="col" className="num">P&amp;L %</th>
              <th scope="col" className="num">Winning streak</th>
              <th scope="col" className="num">Losing streak</th>
            </tr>
          </thead>
          <tbody>
            {years.map(({ year, netPnl, trades, wins, winRatePct, returnPct, winningStreak, losingStreak }) => {
              const partialStart = year === firstYear && report.start > year + "-01-01";
              const partialEnd = year === lastYear && report.end < year + "-12-31";
              return (
                <tr key={year}>
                  <td>
                    <strong>{year}{partialEnd && " YTD"}</strong>
                    {partialStart && <small>From <time dateTime={report.start}>{formatDate(report.start)}</time></small>}
                    {partialEnd && <small>Through <time dateTime={report.end}>{formatDate(report.end)}</time></small>}
                  </td>
                  <td className="num">{trades}</td>
                  <td className={`num ${tone(netPnl)}`}>{netPnl == null ? "Unresolved" : netAmount.format(netPnl)}</td>
                  <td className="num" title={`${wins} wins in ${trades} closed trades`}>{winRatePct == null ? "—" : `${winRatePct.toFixed(2)}%`}</td>
                  <td className={`num ${tone(returnPct)}`}>{signedPercent(returnPct)}</td>
                  <td className="num">{winningStreak ?? "—"}</td>
                  <td className="num">{losingStreak ?? "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="bt-monthly-note">Daily, monthly and yearly P&amp;L % divide net P&amp;L by the strategy’s fixed initial equity{initialEquity > 0 && ` of ${usd(initialEquity)}`}. Streaks are the longest runs of consecutive closed trades in each year. A breakeven trade ends a run.</p>
      <BacktestPnlHistory months={months} />
      <ResearchFiles files={report.downloads} title="Daily results" />
      <DailyReportDetails report={report} />
    </div>
  );
}
