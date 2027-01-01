// Backtests: research strategies side by side. Read-only, and apart from live and
// paper P&L and from the per-strategy reports on Strategies. The server computes every
// statistic from the published snapshot (GET /api/research/strategy-comparison). No
// strategy is called the best: sizes, fills and costs differ too much for that.
import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useStrategies } from "../hooks/useStrategies.js";
import { EquityCurves, RatioChart } from "./comparison/ComparisonCharts.jsx";
import {
  ALL, columnsFor, count, filterComparison, formatDay, formatMonth, formatPublished, money, moneyCents,
  nextSort, percent, ratio, shade, sortStrategies, tone,
} from "./comparison/comparisonData.js";
import Daily from "./comparison/Daily.jsx";
import { freshnessNotes, hasDates, missingCount, staleText } from "./comparison/freshness.js";
import "./strategies.css";
import "./comparison/comparison.css";

const SHOW = {
  days: count, total: money, win_pct: percent, win_streak: count, loss_streak: count, avg_day: moneyCents,
  worst_day: money, max_drawdown: money, return_drawdown: ratio, sharpe: ratio,
};

function Name({ strategy }) {
  return <>{strategy.name}{strategy.flag && <span className="cmp-flag">{strategy.flag}</span>}</>;
}

function Scorecard({ strategies }) {
  const [sort, setSort] = useState({ key: "return_drawdown", direction: "descending" });
  const rows = useMemo(() => sortStrategies(strategies, sort.key, sort.direction), [strategies, sort]);
  const columns = columnsFor(strategies);
  return (
    <section className="card" aria-labelledby="cmp-score">
      <h2 id="cmp-score">Scorecard</h2>
      <p className="cmp-sub">
        Press a column to sort. Days are traded days. A streak is the longest run of winning or losing days, and a $0 day ends
        it. Return/drawdown is total P&amp;L ÷ max drawdown.
      </p>
      <div className="table-scroll">
        <table className="table cmp-table cmp-score">
          <thead>
            <tr>
              {columns.map((c) => (
                <th key={c.key} scope="col" className={(c.text ? "txt" : "") + (c.key === "name" ? " cmp-first" : "")}
                  aria-sort={sort.key === c.key ? sort.direction : undefined}>
                  <button type="button" onClick={() => setSort((s) => nextSort(s, c.key))}>
                    {c.label}
                    <span aria-hidden="true">{sort.key === c.key ? (sort.direction === "ascending" ? "↑" : "↓") : ""}</span>
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.strategy}>
                <th scope="row" className="txt cmp-first"><Name strategy={s} /></th>
                {columns.filter((c) => !c.text).map((c) => (
                  <td key={c.key} className={c.key === "total" ? tone(s.stats.total) : undefined}>{SHOW[c.key](s.stats[c.key])}</td>
                ))}
                {hasDates(strategies) && (
                  <td className={"txt" + (s.behind ? " cmp-late" : "")}>{s.checked_through ? formatDay(s.checked_through) : "Unknown"}</td>
                )}
                <td className="txt muted">{s.fills}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// One shaded P&L cell; "—" when nothing traded.
function Shaded({ value, peers }) {
  if (value == null) return <td className="none">—</td>;
  const strength = shade(value, peers);
  if (!strength) return <td>{money(value)}</td>;
  return <td className={"cmp-shade " + tone(value)} style={{ "--shade": strength + "%" }}>{money(value)}</td>;
}

function Years({ strategies, years, through }) {
  return (
    <section className="card" aria-labelledby="cmp-years">
      <h2 id="cmp-years">P&amp;L by year</h2>
      <p className="cmp-sub">Each strategy starts when its option data does, so its first year can be partial. The latest year runs through {formatDay(through)}.</p>
      <div className="table-scroll">
        <table className="table cmp-table">
          <thead>
            <tr><th scope="col" className="txt cmp-first">Strategy</th>{years.map((y) => <th key={y} scope="col">{y}</th>)}</tr>
          </thead>
          <tbody>
            {strategies.map((s) => (
              <tr key={s.strategy}>
                <th scope="row" className="txt cmp-first"><Name strategy={s} /></th>
                {years.map((y) => <Shaded key={y} value={s.years[y]} peers={Object.values(s.years)} />)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Months({ strategies, months, group }) {
  return (
    <section className="card" aria-labelledby="cmp-months">
      <h2 id="cmp-months">P&amp;L by month</h2>
      <p className="cmp-sub">
        <b>Month total adds 1 unit of each strategy shown. It is not a portfolio result.</b> Larger strategies weigh most in
        it. Shading compares months within one strategy. “—” means no trades that month.
        {group && <> Best month: {formatMonth(group.best_month.month)}, {money(group.best_month.total)}. Worst: {formatMonth(group.worst_month.month)}, {money(group.worst_month.total)}.</>}
      </p>
      <div className="cmp-month-box" role="region" aria-labelledby="cmp-months" tabIndex={0}>
        <table className="table cmp-table cmp-months">
          <thead>
            <tr>
              <th scope="col" className="txt cmp-first">Month</th>
              {strategies.map((s) => <th key={s.strategy} scope="col"><Name strategy={s} /></th>)}
              <th scope="col" className="cmp-total">Month total</th>
            </tr>
          </thead>
          <tbody>
            {months.map((m) => (
              <tr key={m}>
                <th scope="row" className="txt cmp-first">{formatMonth(m)}</th>
                {strategies.map((s) => <Shaded key={s.strategy} value={s.months[m]} peers={Object.values(s.months)} />)}
                <td className={"cmp-total " + tone(group.months[m])}>{money(group.months[m])}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row" className="txt cmp-first">Total</th>
              {strategies.map((s) => <td key={s.strategy} className={tone(s.stats.total)}>{money(s.stats.total)}</td>)}
              <td className={"cmp-total " + tone(group?.total)}>{money(group?.total)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </section>
  );
}

function Rules({ strategies }) {
  const gaps = strategies.some((s) => missingCount(s) !== null);
  return (
    <section className="card" aria-labelledby="cmp-rules">
      <h2 id="cmp-rules">Rules and caveats</h2>
      <p className="cmp-sub">“Gross” means the result leaves out commissions, the half-spread, or both.{gaps && " Days left out are ones inside a strategy's range that couldn't be tested, because market data was missing."}</p>
      <div className="table-scroll">
        <table className="table cmp-table">
          <thead>
            <tr>{["Strategy", "Rules", "Fills", "Caveat", ...(gaps ? ["Days left out"] : [])].map((h) => <th key={h} scope="col" className="txt">{h}</th>)}</tr>
          </thead>
          <tbody>
            {strategies.map((s) => (
              <tr key={s.strategy}>
                <th scope="row" className="txt"><Name strategy={s} /></th>
                <td className="txt wrap">{s.config}</td>
                <td className="txt wrap">{s.fills}</td>
                <td className="txt wrap muted">{s.note || "—"}</td>
                {gaps && <td className="txt">{missingCount(s) === null ? "Unknown" : count(missingCount(s))}</td>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// Everything once a snapshot is here. Exported for the render tests.
// `appRows`: the Strategies page's list, for its names in the daily view.
export function Comparison({ data, appRows = null }) {
  const [underlying, setUnderlying] = useState(ALL);
  const { strategies, group, months, years } = useMemo(() => filterComparison(data, underlying), [data, underlying]);
  const notes = freshnessNotes(strategies);
  const stale = staleText(data);
  return (
    <>
      {stale && <div className="banner warn" role="status">{stale}</div>}
      <div className="sd-view-switch cmp-filter" role="group" aria-label="Underlying">
        {[ALL, ...data.underlyings].map((u) => (
          <button key={u} type="button" aria-pressed={u === underlying} onClick={() => setUnderlying(u)}>{u}</button>
        ))}
      </div>
      <p className="cmp-basis">
        P&amp;L is in dollars per 1 unit: 1 contract, spread, fly or condor. Sizes differ, and most strategies leave out trading
        costs while a few include them, so totals are not like for like. The per-strategy backtests under Strategies can show
        different numbers for QQQ and XSP, because their data and rules differ.
      </p>
      {notes.length > 0 && (
        <ul className="cmp-notes" aria-label="Missing or late data">
          {notes.map((n) => <li key={n.text}><b>{n.names}:</b> {n.text}</li>)}
        </ul>
      )}
      <Daily strategies={strategies} all={data.strategies} appRows={appRows} underlying={underlying} />
      <Scorecard strategies={strategies} />
      <div className="cmp-pair">
        <section className="card" aria-labelledby="cmp-ratio">
          <h2 id="cmp-ratio">Return/drawdown</h2>
          <p className="cmp-sub">Total P&amp;L for each $1 of max drawdown, so position size drops out.{strategies.some((s) => s.flag) && " A striped bar is flagged: its result looks better than it should."}</p>
          <RatioChart strategies={strategies} />
        </section>
        <Years strategies={strategies} years={years} through={data.data_through} />
      </div>
      <Months strategies={strategies} months={months} group={group} />
      <section className="card" aria-labelledby="cmp-equity">
        <h2 id="cmp-equity">Equity curves</h2>
        <p className="cmp-sub">Running total per strategy. Each chart has its own dollar scale; the dates line up. The dashed line is $0.</p>
        <EquityCurves strategies={strategies} />
      </section>
      <Rules strategies={strategies} />
    </>
  );
}

// Loading, a failed request, nothing published, or a snapshot the server can't read.
export function ComparisonState({ data, error, onRetry }) {
  if (!data && !error) return <div className="card cmp-state" role="status"><p>Loading backtests…</p></div>;
  const [title, text] = error
    ? ["Backtests couldn't be loaded", error]
    : data.status === "not_published"
      ? ["Not published yet", "No backtest comparison has been published on this server. It appears here after the publish script has run."]
      : ["The published comparison can't be read", "The file on this server is damaged or from another version. Publish it again."];
  return (
    <div className="card cmp-state" role={error ? "alert" : "status"}>
      <h2>{title}</h2>
      <p>{text}</p>
      <button type="button" className="btn" onClick={onRetry}>Try again</button>
    </div>
  );
}

export default function BacktestsTab() {
  const [state, setState] = useState({ data: null, error: null });
  const [attempt, setAttempt] = useState(0);
  const directory = useStrategies();
  useEffect(() => {
    let alive = true;
    setState({ data: null, error: null });
    api.strategyComparison().then(
      (data) => alive && setState({ data, error: null }),
      (e) => alive && setState({ data: null, error: e.message || "Request failed" }),
    );
    return () => {
      alive = false;
    };
  }, [attempt]);
  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  const { data, error } = state;
  const published = data?.status === "published";
  return (
    <div className="cmp-tab">
      <header className="page-head">
        <div>
          <h1>Backtests</h1>
          <p className="page-description">Research strategies compared on past prices. Separate from live and paper P&amp;L.</p>
          <p className="cmp-meta">
            <span className="cmp-badge">Backtest, not live results</span>
            {published && <span>Data through {formatDay(data.data_through)}</span>}
            {published && <span>Published {formatPublished(data.published_at)}</span>}
          </p>
        </div>
      </header>
      {published ? <Comparison data={data} appRows={directory.data?.strategies} /> : <ComparisonState data={data} error={error} onRetry={retry} />}
    </div>
  );
}
