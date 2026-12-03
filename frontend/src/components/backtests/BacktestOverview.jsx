import { useMemo } from "react";
import { usd } from "../strategyUi.jsx";
import BacktestMetrics from "./BacktestMetrics.jsx";
import BacktestPnlTree from "./BacktestPnlTree.jsx";
import { DailyReportDetails, ResearchFiles } from "./ResearchReport.jsx";
import { backtestPnlMonths, backtestPnlYears } from "./backtestPnlMonths.js";
import "./backtestOverview.css";

const dateFormat = new Intl.DateTimeFormat("en-US", {
  month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
});
const formatDate = (iso) => dateFormat.format(new Date(iso + "T12:00:00Z"));

// The shared daily-backtest overview (SPY, QQQ, XSP). A strategy can add one note under
// the metrics and one section of its own after the shared parts.
export default function BacktestOverview({ report, strategyKey, note = null, extras = null }) {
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
      {note && <p className="bt-overview-note">{note}</p>}
      <h3>P&amp;L by year, month and day</h3>
      <BacktestPnlTree strategyKey={strategyKey} report={report} years={years} months={months}
        firstYear={firstYear} lastYear={lastYear} />
      <p className="bt-monthly-note">Open a year for its months, a month for its days, and a day for its trade. Daily, monthly and yearly P&amp;L % divide net P&amp;L by the strategy’s fixed initial equity{initialEquity > 0 && ` of ${usd(initialEquity)}`}. Win rate is the share of closed trades with a net profit. Streaks are the longest runs of consecutive closed trades in each year. A breakeven trade ends a run.</p>
      <ResearchFiles files={report.downloads} title="Daily results" />
      <DailyReportDetails report={report} />
      {extras}
    </div>
  );
}
