// The XSP iron fly's full backtest (report kind "full-backtest"): a plain verdict,
// one-fly and $5,000-account figures, P&L by year and spread, the cumulative curve,
// the shared year → month → day → trade table, cost sensitivity, stops by hour,
// worst days, and the method behind it.
import { useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { signedUsd, tone, usd } from "../strategyUi.jsx";
import BacktestPnlTree from "./BacktestPnlTree.jsx";
import { PerformanceCurve } from "./ReplayReport.jsx";
import { ResearchFiles } from "./ResearchReport.jsx";
import { backtestPnlMonths, backtestPnlYears } from "./backtestPnlMonths.js";
import { curveRows, matrixPivot, stopsByHour, verdictFacts, yearBySpread } from "./fullBacktest.js";
import "./backtestOverview.css";
import "./fullBacktest.css";

const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const formatDate = (iso) => dateFormat.format(new Date(iso + "T12:00:00Z"));
const pct = (x, digits = 1) => (x == null ? "—" : `${(x * 100).toFixed(digits)}%`);
const spreadLabel = (s) => `$${Number(s).toFixed(2)}`;
const axisUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 });
const SERIES = { "0.00": "#b8c4d2", "0.05": "var(--accent)", "0.10": "#7d8ca0" };

function Verdict({ f, report }) {
  return (
    <div className="fb-verdict">
      <p>
        <b className={tone(f.totalPnl)}>{signedUsd(f.totalPnl)}</b> over {f.traded} days for one fly at realistic costs.{" "}
        A {usd(f.accountStart)} account fell to <b className="neg">{usd(f.accountLow)}</b>
        {f.accountLowWhen ? ` by ${f.accountLowWhen}` : ""} and could not trade for {f.sitOutDays} days.
      </p>
      <p className="fb-verdict-note">
        {f.gaps} of {f.sessions} sessions ({pct(f.gapShare, 0)}) had no usable data. No Alpaca XSP option data before{" "}
        {formatDate(report.start)}. Fills use trade prints, not quotes, with a modeled {spreadLabel(f.width)} spread.
      </p>
    </div>
  );
}

function Figures({ report, f }) {
  const h = report.headline || {};
  const eq = h.equity_5k || {};
  return (
    <div className="fb-figures">
      <section>
        <h3>One fly</h3>
        <dl className="replay-metrics account-metrics">
          <div><dt>Net P&amp;L</dt><dd className={tone(h.total_pnl)}>{signedUsd(h.total_pnl)}</dd></div>
          <div><dt>Average per day</dt><dd className={tone(h.avg_pnl)}>{signedUsd(h.avg_pnl)}</dd></div>
          <div><dt>Win rate</dt><dd>{pct(h.win_rate)}</dd></div>
          <div><dt>Profit factor</dt><dd>{h.profit_factor?.toFixed(2) ?? "—"}</dd></div>
          <div><dt>Max drawdown</dt><dd className="neg">{signedUsd(h.max_drawdown)}</dd></div>
          <div><dt>Days traded</dt><dd>{h.traded} <small>of {h.sessions}</small></dd></div>
          <div><dt>Call stopped</dt><dd>{pct(h.stop_hit_rate?.short_call, 0)}</dd></div>
          <div><dt>Put stopped</dt><dd>{pct(h.stop_hit_rate?.short_put, 0)}</dd></div>
        </dl>
      </section>
      <section>
        <h3>{usd(eq.start)} account</h3>
        <dl className="replay-metrics account-metrics">
          <div><dt>Ending equity</dt><dd>{usd(eq.end)}</dd></div>
          <div><dt>Return</dt><dd className={tone(eq.return_pct)}>{eq.return_pct == null ? "—" : `${eq.return_pct > 0 ? "+" : eq.return_pct < 0 ? "−" : ""}${Math.abs(eq.return_pct).toFixed(1)}%`}</dd></div>
          <div><dt>Lowest equity</dt><dd className="neg">{usd(f.accountLow)}</dd></div>
          <div><dt>Days sat out</dt><dd>{eq.equity_skipped_days ?? "—"}</dd></div>
        </dl>
      </section>
    </div>
  );
}

function YearBars({ perYearBySpread, headlineWidth }) {
  const { spreads, rows } = useMemo(() => yearBySpread(perYearBySpread), [perYearBySpread]);
  if (!rows.length) return null;
  const lead = Number(headlineWidth).toFixed(2);
  return (
    <figure className="fb-chart">
      <ResponsiveContainer width="100%" height={220}>
        <BarChart data={rows} margin={{ top: 8, right: 8, bottom: 0, left: 0 }} barGap={2} accessibilityLayer
          aria-label="Net P&L by year for each modeled spread">
          <CartesianGrid vertical={false} stroke="var(--border-soft)" />
          <XAxis dataKey="year" tick={{ fontSize: 11, fill: "var(--muted)" }} tickLine={false} axisLine={false} />
          <YAxis tickFormatter={(n) => axisUsd.format(n)} tick={{ fontSize: 11, fill: "var(--muted)" }} width={56}
            tickLine={false} axisLine={false} />
          <ReferenceLine y={0} stroke="var(--border)" />
          <Tooltip formatter={(v, name) => [signedUsd(v), `${spreadLabel(name)} spread`]}
            contentStyle={{ border: "1px solid var(--border)", borderRadius: 8, fontSize: 12, boxShadow: "none" }} />
          {spreads.map((s) => (
            <Bar key={s} dataKey={s} name={s} fill={SERIES[s] || "#9aa8b8"} radius={[2, 2, 0, 0]} isAnimationActive={false} />
          ))}
        </BarChart>
      </ResponsiveContainer>
      <figcaption className="fb-legend">
        {spreads.map((s) => (
          <span key={s} className={s === lead ? "lead" : ""}>
            <i style={{ background: SERIES[s] || "#9aa8b8" }} aria-hidden="true" />
            {spreadLabel(s)} spread{s === lead ? " (headline)" : ""}
          </span>
        ))}
      </figcaption>
    </figure>
  );
}

function Curve({ report, f }) {
  const [mode, setMode] = useState("fly");
  const { rows, initialEquity } = useMemo(() => curveRows(report, mode), [report, mode]);
  return (
    <section className="fb-curve">
      <div className="fb-section-head">
        <h3>Cumulative P&amp;L</h3>
        <div className="sd-view-switch" role="group" aria-label="Curve">
          <button aria-pressed={mode === "fly"} onClick={() => setMode("fly")}>One fly</button>
          <button aria-pressed={mode === "account"} onClick={() => setMode("account")}>{usd(f.accountStart)} account</button>
        </div>
      </div>
      <PerformanceCurve rows={rows} initialEquity={initialEquity} />
      {mode === "account" && (
        <p className="bt-monthly-note">
          Sized at 1 fly per {usd(f.accountStart)} of equity. It fell to {usd(f.accountLow)}
          {f.accountLowWhen ? ` by ${f.accountLowWhen}` : ""}, then sat out {f.sitOutDays} days because it could not cover
          one fly's maximum loss. Flat stretches are those days.
        </p>
      )}
    </section>
  );
}

function Sensitivity({ report }) {
  const headline = report.matrix?.find((m) => m.headline);
  const [fee, setFee] = useState(headline?.fee_per_contract);
  const p = useMemo(() => matrixPivot(report.matrix, fee), [report.matrix, fee]);
  if (!p.rows.length) return null;
  const ub = report.upper_bounds || {};
  return (
    <section className="fb-sensitivity">
      <div className="fb-section-head">
        <h3>Cost and fill sensitivity</h3>
        {p.fees.length > 1 && (
          <div className="sd-view-switch" role="group" aria-label="Fee per contract">
            {p.fees.map((x) => (
              <button key={x} aria-pressed={x === p.fee} onClick={() => setFee(x)}>{usd(x)} fee</button>
            ))}
          </div>
        )}
      </div>
      <div className="table-scroll">
        <table className="table fb-pivot" aria-label="Net P&L by test and modeled spread">
          <thead>
            <tr>
              <th scope="col">Test</th>
              {p.spreads.map((s) => <th key={s} scope="col" className="num">{spreadLabel(s)} spread</th>)}
            </tr>
          </thead>
          <tbody>
            {p.rows.map((row) => (
              <tr key={row.label}>
                <th scope="row">{row.label}</th>
                {row.cells.map((c, i) => (
                  <td key={p.spreads[i]} className={"num" + (c?.headline ? " fb-headline" : "")}>
                    {c ? (
                      <>
                        <b className={tone(c.total_pnl)}>{signedUsd(c.total_pnl)}</b>
                        <small>PF {c.profit_factor?.toFixed(2) ?? "—"} · DD {signedUsd(c.max_drawdown)}</small>
                      </>
                    ) : "—"}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="bt-monthly-note">
        Outlined: the headline test. One fly a day; PF is profit factor, DD max drawdown.
        {ub.next_minute_confirmation && ` Optimistic, with look-ahead fills: ${signedUsd(ub.next_minute_confirmation.total_pnl)} if stops confirm on the next minute`}
        {ub.five_minute_confirmation && `, ${signedUsd(ub.five_minute_confirmation.total_pnl)} on the next five minutes`}
        {ub.next_minute_confirmation && "."}
      </p>
    </section>
  );
}

function StopsByHour({ stopHours }) {
  const { rows, max } = useMemo(() => stopsByHour(stopHours), [stopHours]);
  if (!rows.length) return null;
  return (
    <section className="fb-panel">
      <h3>Stops by time of day</h3>
      <table className="fb-bars" aria-label="Stopped short legs by time of day">
        <thead>
          <tr><th scope="col">ET</th><th scope="col">Call</th><th scope="col">Put</th></tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.bucket}>
              <th scope="row">{r.bucket}</th>
              <td><span className="fb-bar" style={{ width: `${(r.call / max) * 100}%` }} /><em>{r.call}</em></td>
              <td><span className="fb-bar put" style={{ width: `${(r.put / max) * 100}%` }} /><em>{r.put}</em></td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function WorstDays({ days = [] }) {
  if (!days.length) return null;
  const stops = (s) => (s?.length ? s.map((x) => (x === "short_call" ? "call" : x === "short_put" ? "put" : x)).join(", ") : "none");
  return (
    <section className="fb-panel">
      <h3>Worst days</h3>
      <table className="fb-worst" aria-label="Worst days">
        <thead>
          <tr>
            <th scope="col">Date</th>
            <th scope="col" className="num">P&amp;L</th>
            <th scope="col" className="num">Body</th>
            <th scope="col" className="num">Settle</th>
            <th scope="col">Stopped</th>
          </tr>
        </thead>
        <tbody>
          {days.map((d) => (
            <tr key={d.date}>
              <td>{formatDate(d.date)}</td>
              <td className="num neg">{signedUsd(d.pnl)}</td>
              <td className="num">{d.body}</td>
              <td className="num">{d.settle?.toFixed(2)}</td>
              <td>{stops(d.stops)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function Method({ report }) {
  const r = report.rules || {};
  const gaps = report.data_gaps?.reasons || {};
  const skips = report.rule_skips?.reasons || {};
  const settle = report.headline?.settlement_sources || {};
  const rec = report.reconciliation?.["alpaca_replay_w0.05"];
  return (
    <details className="research-method fb-method">
      <summary>Method and data</summary>
      <dl className="sd-kv">
        {Object.entries(r).map(([k, v]) => (
          <div key={k}><dt>{k.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase())}</dt><dd>{String(v)}</dd></div>
        ))}
      </dl>
      {report.basis && <p>{report.basis}</p>}
      {report.fees_note && <p>{report.fees_note}</p>}
      <p>
        Data gaps ({report.data_gaps?.total ?? 0}): {Object.entries(gaps).map(([k, n]) => `${k} (${n})`).join("; ")}.
        {" "}Rule skips ({report.rule_skips?.total ?? 0}): {Object.entries(skips).map(([k, n]) => `${k} (${n})`).join("; ")}.
      </p>
      <p>Settlement values: {Object.entries(settle).map(([k, n]) => `${k} ${n}`).join(", ")}.</p>
      {rec && (
        <p>
          Checked against the earlier Alpaca replay on the same settings: {signedUsd(rec.new_total_same_window)} here vs{" "}
          {signedUsd(rec.old_total)} there at a $0.05 spread, over the same window.
        </p>
      )}
      <ResearchFiles files={report.downloads} title="Daily results" />
    </details>
  );
}

export default function FullBacktestOverview({ report, strategyKey }) {
  const f = useMemo(() => verdictFacts(report), [report]);
  const months = useMemo(() => backtestPnlMonths(report), [report]);
  const years = useMemo(() => backtestPnlYears(report, months), [report, months]);
  return (
    <div className="bt-overview fb">
      <h2>Full backtest</h2>
      <p className="sd-card-meta">
        <time dateTime={report.start}>{formatDate(report.start)}</time> to <time dateTime={report.end}>{formatDate(report.end)}</time>,
        one XSP 0DTE iron fly a day, net of Alpaca fees.
      </p>
      <Verdict f={f} report={report} />
      <Figures report={report} f={f} />
      <h3>P&amp;L by year and spread</h3>
      <YearBars perYearBySpread={report.per_year_by_spread} headlineWidth={report.headline?.width ?? 0.05} />
      <Curve report={report} f={f} />
      <h3>P&amp;L by year, month and day</h3>
      <BacktestPnlTree strategyKey={strategyKey} report={report} years={years} months={months}
        firstYear={Number(report.start.slice(0, 4))} lastYear={Number(report.end.slice(0, 4))} />
      <p className="bt-monthly-note">
        One fly a day. Open a year for its months, a month for its days, and a day for its trade. P&amp;L % is of the {usd(f.accountStart)} starting equity.
      </p>
      <Sensitivity report={report} />
      <div className="fb-panels">
        <StopsByHour stopHours={report.stop_hours} />
        <WorstDays days={report.worst_days} />
      </div>
      <Method report={report} />
    </div>
  );
}
