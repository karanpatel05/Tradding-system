import { useMemo, useState } from "react";
import { api } from "../../api.js";
import { signedUsd, tone, usd } from "../strategyUi.jsx";
import BacktestPnlHistory from "./BacktestPnlHistory.jsx";
import { PerformanceCurve } from "./ReplayReport.jsx";
import "./researchReport.css";

const modeNames = {
  hold: "Hold to expiration",
  stop125: "1.25× stop per short leg",
  stop150: "1.5× stop per short leg",
  stop200: "2× stop per short leg",
  stopbe: "1.5× stop, then breakeven",
  stopt125: "1.5× stop, then 1.25×",
  stopl200: "1.5× stop, then 2×",
  exitall: "Close the fly at the first 1.5× stop",
  stopvert: "Close each vertical at its 1.5× stop",
};

const signedMoney = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 0, maximumFractionDigits: 2, signDisplay: "exceptZero",
});
const sessionDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const displayDate = (date) => sessionDate.format(new Date(date + "T12:00:00Z"));
const signedPercent = (value) => value == null ? "—"
  : `${value < 0 ? "−" : value > 0 ? "+" : ""}${Math.abs(value).toFixed(2)}%`;

function ResearchFiles({ files, title }) {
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

export function DailyBacktestReport({ report }) {
  const { summary, performance, costs, cost_model: costModel, sessions, missing_dates: missingDates, skipped_dates: skippedDates = [],
    unresolved_dates: unresolvedDates = [], intrinsic_exits: intrinsicExits = 0 } = report;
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
      <p className="sd-card-meta">
        From <time dateTime={report.start}>{displayDate(report.start)}</time> through{" "}
        <time dateTime={report.end}>{displayDate(report.end)}</time>.
        {" "}Updates daily through the previous trading day.
      </p>
      {report.method && <p className="research-method">{report.method}</p>}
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
        <div><dt>Winning trades</dt><dd>{summary.wins} <small>of {summary.trades}</small></dd></div>
        <div><dt>{performance ? "Max drawdown ($)" : "Max drawdown"}</dt><dd className={tone(partial ? null : summary.max_drawdown)}>{signedUsd(partial ? null : summary.max_drawdown)}</dd></div>
        {performance && <div><dt>Max drawdown (%)</dt><dd className={tone(performance.max_drawdown_pct)}>{signedPercent(performance.max_drawdown_pct)}</dd></div>}
      </dl>
      {performance && <p className="research-method">
        Equity tracks one spread per trade at a fixed size. Percentage drawdown uses the prior equity peak.
      </p>}
      {costModel && <details className="research-method">
        <summary>Alpaca fee assumptions</summary>
        <p>{costModel.description} <a href={costModel.source_url} target="_blank" rel="noreferrer">Alpaca brokerage fee schedule</a></p>
      </details>}
      {report.kind === "research-period" && missingDates.length > 0 && (
        <p className="research-method">
          {missingDates.length} {missingDates.length === 1 ? "session lacked" : "sessions lacked"} entry data
          {" ("}{missingDates.map(displayDate).join(", ")}).
        </p>
      )}
      {report.kind === "daily-backtest" && <>
        <SessionDates dates={missingDates} description="with missing data" />
        <SessionDates dates={skippedDates} description="skipped under the trading rules" />
        <SessionDates dates={unresolvedDates} description="with unresolved exits" />
        {intrinsicExits > 0 && <p className="research-method">
          {intrinsicExits} {intrinsicExits === 1 ? "spread used a modeled intrinsic-value exit" : "spreads used modeled intrinsic-value exits"}.
        </p>}
      </>}
      {partial ? <p className="sd-outcome warn">Unresolved exits leave ending equity, total return and drawdown unknown.</p>
        : <PerformanceCurve rows={curve} initialEquity={performance?.initial_equity} />}
      <BacktestPnlHistory report={report} />
      <ResearchFiles files={report.downloads} title="Daily results" />
    </div>
  );
}

function ScenarioResults({ scenarios, daysTraded }) {
  const [wing, setWing] = useState(10);
  const [exit, setExit] = useState("stop150");
  const [spread, setSpread] = useState(0.01);
  const wings = [...new Set(scenarios.map((row) => row.wing_width))].sort((a, b) => a - b);
  const wingRows = scenarios.filter((row) => row.wing_width === (wings.includes(wing) ? wing : wings[0]));
  const exits = [...new Set(wingRows.map((row) => row.mode))];
  const exitRows = wingRows.filter((row) => row.mode === (exits.includes(exit) ? exit : exits[0]));
  const spreads = exitRows.map((row) => row.half_spread).sort((a, b) => a - b);
  const row = exitRows.find((r) => r.half_spread === spread) || exitRows[0];

  return (
    <>
      <div className="research-controls">
        <label className="bt-report-select">Wing width
          <select value={row.wing_width} onChange={(e) => setWing(Number(e.target.value))}>
            {wings.map((w) => <option key={w} value={w}>${w}</option>)}
          </select>
        </label>
        <label className="bt-report-select">Exit rule
          <select value={row.mode} onChange={(e) => setExit(e.target.value)}>
            {exits.map((mode) => <option key={mode} value={mode}>{modeNames[mode] ?? mode}</option>)}
          </select>
        </label>
        <label className="bt-report-select">Half-spread
          <select value={row.half_spread} onChange={(e) => setSpread(Number(e.target.value))}>
            {spreads.map((s) => <option key={s} value={s}>${s.toFixed(2)} per side (${(s * 2).toFixed(2)} full width)</option>)}
          </select>
        </label>
      </div>
      <dl className="replay-metrics">
        <div><dt>Net P&amp;L</dt><dd className={tone(row.total_pnl)}>{signedMoney.format(row.total_pnl)}</dd></div>
        <div><dt>Win rate</dt><dd>{row.win_rate_pct.toFixed(1)}%</dd></div>
        <div><dt>Max drawdown</dt><dd className={tone(row.max_drawdown)}>{signedMoney.format(row.max_drawdown)}</dd></div>
        <div><dt>Traded sessions</dt><dd>{daysTraded}</dd></div>
      </dl>
      <div className="replay-facts">
        <span>Average day <b>{signedMoney.format(row.avg_day)}</b></span>
        <span>Best day <b>{signedMoney.format(row.best_day)}</b></span>
        <span>Worst day <b>{signedMoney.format(row.worst_day)}</b></span>
        <span>Annualized Sharpe <b>{row.sharpe == null ? "—" : row.sharpe.toFixed(2)}</b></span>
      </div>
    </>
  );
}

export default function ResearchReport({ report }) {
  return (
    <div className="replay-report research-report">
      <p className="research-method">
        The SPY0DTEIronFly study enters one iron fly at 9:45 a.m. ET. It models fills around VWAP and
        charges $0.035 per contract. Missing wing prices use Black–Scholes estimates.
        Legs held to expiration are valued at intrinsic value.
      </p>
      {report.scenarios.length > 0 ? (
        <ScenarioResults scenarios={report.scenarios} daysTraded={report.days_traded} />
      ) : <p className="bt-status">No scenarios were saved in the research summary.</p>}
      <ResearchFiles files={report.downloads} title="Source files" />
    </div>
  );
}
