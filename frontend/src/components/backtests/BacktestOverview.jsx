import { useMemo } from "react";
import { tone } from "../strategyUi.jsx";
import BacktestMetrics from "./BacktestMetrics.jsx";
import { MonthlyPerformance } from "./BacktestPnlHistory.jsx";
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
  return (
    <div className="bt-overview">
      <h2>Performance metrics</h2>
      <p className="sd-card-meta">
        Backtest from <time dateTime={report.start}>{formatDate(report.start)}</time> through{" "}
        <time dateTime={report.end}>{formatDate(report.end)}</time>, net of commissions and estimated fees.
      </p>
      <BacktestMetrics report={report} />
      {report.unresolved_dates?.length > 0 && (
        <p className="sd-outcome warn">Unresolved exits leave ending equity, return and drawdown unknown.</p>
      )}
      <h3>Yearly P&amp;L</h3>
      <div className="table-scroll">
        <table className="table" aria-label="Yearly P&L">
          <thead>
            <tr><th scope="col">Year</th><th scope="col" className="num">Closed trades</th><th scope="col" className="num">Net P&amp;L</th></tr>
          </thead>
          <tbody>
            {years.map(({ year, netPnl, trades }) => {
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
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {months.length > 0 && <MonthlyPerformance months={months} />}
    </div>
  );
}
