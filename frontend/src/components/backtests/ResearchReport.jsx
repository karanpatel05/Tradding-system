import { useMemo } from "react";
import { api } from "../../api.js";
import { PerformanceCurve } from "./ReplayReport.jsx";
import "./researchReport.css";

const sessionDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const displayDate = (date) => sessionDate.format(new Date(date + "T12:00:00Z"));

export function ResearchFiles({ files = [], title }) {
  if (!files.length) return null;
  return (
    <section aria-label={title} className="research-files">
      <h3>{title}</h3>
      <ul>
        {files.map((file) => (
          <li key={file.filename}><a href={`${api.base}${file.url}`} download={file.filename}>{file.label}</a></li>
        ))}
      </ul>
    </section>
  );
}

function SessionDates({ dates, description }) {
  if (!dates.length) return null;
  return (
    <details className="research-method">
      <summary>{dates.length} {dates.length === 1 ? "session" : "sessions"} {description}</summary>
      <p>{dates.map(displayDate).join(", ")}</p>
    </details>
  );
}

export function DailyReportDetails({ report }) {
  const { performance, cost_model: costModel, sessions, missing_dates: missingDates, skipped_dates: skippedDates = [],
    unresolved_dates: unresolvedDates = [], intrinsic_exits: intrinsicExits = 0, pin_dates: pinDates = [] } = report;
  const partial = unresolvedDates.length > 0;
  const curve = useMemo(() => {
    // The daily export records six decimals. Sum at its precision for the equity curve.
    let total = 0;
    return sessions.map(({ date, pnl }) => {
      total += Math.round(pnl * 1e6);
      return { date, traded: true, cumulative: total / 1e6 };
    });
  }, [sessions]);
  return (
    <div className="replay-report research-report">
      {report.method && <p className="research-method">{report.method}</p>}
      {performance && <p className="research-method">
        Equity tracks one spread per trade at a fixed size. Percentage drawdown uses the prior equity peak.
      </p>}
      {costModel && <details className="research-method">
        <summary>Alpaca fee assumptions</summary>
        <p>{costModel.description} <a href={costModel.source_url} target="_blank" rel="noreferrer">Alpaca brokerage fee schedule</a></p>
      </details>}
      {report.kind === "daily-backtest" && <>
        <SessionDates dates={missingDates} description="with missing data" />
        <SessionDates dates={skippedDates} description="skipped under the trading rules" />
        <SessionDates dates={unresolvedDates} description="with unresolved exits" />
        <SessionDates dates={pinDates} description="were pin days: held, assigned at the 16:00 close" />
        {intrinsicExits > 0 && <p className="research-method">
          {intrinsicExits} {intrinsicExits === 1 ? "spread used a modeled intrinsic-value exit" : "spreads used modeled intrinsic-value exits"}.
        </p>}
      </>}
      {partial ? <p className="sd-outcome warn">Unresolved exits leave ending equity, total return and drawdown unknown.</p>
        : <PerformanceCurve rows={curve} initialEquity={performance?.initial_equity} />}
    </div>
  );
}
