// The XSP iron fly's full backtest (report kind "full-backtest"). It renders the same
// overview as SPY and QQQ (metrics, year → month → day → trade table, download, method),
// with one note under the metrics about the $5,000 compounding account, and one section
// of XSP-only material: that account, P&L by spread, cost sensitivity, stops by time of
// day, worst days and data notes.
import { useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { signedUsd, tone, usd } from "../strategyUi.jsx";
import BacktestOverview from "./BacktestOverview.jsx";
import { PerformanceCurve } from "./ReplayReport.jsx";
import { curveRows, matrixPivot, stopsByHour, verdictFacts, yearBySpread } from "./fullBacktest.js";
import "./fullBacktest.css";

const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const formatDate = (iso) => dateFormat.format(new Date(iso + "T12:00:00Z"));
const signedPct = (x) => (x == null ? "—" : `${x > 0 ? "+" : x < 0 ? "−" : ""}${Math.abs(x).toFixed(1)}%`);
const spreadLabel = (s) => `$${Number(s).toFixed(2)}`;
const axisUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 });
const SERIES = { "0.00": "#b8c4d2", "0.05": "var(--accent)", "0.10": "#7d8ca0" };

// The one sentence under the metrics: the metrics are one fly on fixed equity, so say
// plainly what a real $5,000 account would have done.
function AccountNote({ f }) {
  return (
    <>
      A {usd(f.accountStart)} account sized at 1 fly per {usd(f.accountStart)} of equity fell to{" "}
      <b className="neg">{usd(f.accountLow)}</b>
      {f.accountLowWhen ? ` by ${f.accountLowWhen}` : ""} and sat out {f.sitOutDays} days
      {f.flyMaxDrawdown != null && f.accountStart != null && Math.abs(f.flyMaxDrawdown) > f.accountStart
        ? `; one fly's worst drawdown (${signedUsd(f.flyMaxDrawdown)}) was larger than the whole account.`
        : "."}
    </>
  );
}

function Account({ report, f }) {
  const { rows, initialEquity } = useMemo(() => curveRows(report, "account"), [report]);
  return (
    <section className="fb-account">
      <h4>{usd(f.accountStart)} compounding account</h4>
      <dl className="replay-metrics account-metrics">
        <div><dt>Ending equity</dt><dd>{usd(f.accountEnd)}</dd></div>
        <div><dt>Return</dt><dd className={tone(f.returnPct)}>{signedPct(f.returnPct)}</dd></div>
        <div><dt>Lowest equity</dt><dd className="neg">{usd(f.accountLow)}</dd></div>
        <div><dt>Days sat out</dt><dd>{f.sitOutDays ?? "—"}</dd></div>
      </dl>
      <PerformanceCurve rows={rows} initialEquity={initialEquity} />
      <p className="bt-monthly-note">
        Sized at 1 fly per {usd(f.accountStart)} of equity, so it could not trade while equity was below one fly's maximum
        loss. Flat stretches are those days. The metrics above use one fly on a fixed {usd(f.accountStart)} instead.
      </p>
    </section>
  );
}

function YearBars({ perYearBySpread, headlineWidth }) {
  const { spreads, rows } = useMemo(() => yearBySpread(perYearBySpread), [perYearBySpread]);
  if (!rows.length) return null;
  const lead = Number(headlineWidth).toFixed(2);
  return (
    <section>
      <h4>P&amp;L by year and spread</h4>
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
              {spreadLabel(s)} spread{s === lead ? " (used above)" : ""}
            </span>
          ))}
        </figcaption>
      </figure>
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
    <section>
      <div className="fb-section-head">
        <h4>Cost and fill sensitivity</h4>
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
        Outlined: the test used above. One fly a day; PF is profit factor, DD max drawdown.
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
      <h4>Stops by time of day</h4>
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
      <h4>Worst days</h4>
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

function DataNotes({ report, f }) {
  const gaps = report.data_gaps?.reasons || {};
  const skips = report.rule_skips?.reasons || {};
  const settle = report.headline?.settlement_sources || {};
  const rec = report.reconciliation?.["alpaca_replay_w0.05"];
  return (
    <section className="fb-notes">
      <h4>Data</h4>
      <p>
        {f.gaps} of {f.sessions} sessions ({f.gapShare == null ? "—" : `${Math.round(f.gapShare * 100)}%`}) had no usable
        data, and there is no Alpaca XSP option data before {formatDate(report.start)}. Fills use trade prints, not quotes,
        with a modeled {spreadLabel(f.width)} spread.
      </p>
      <p>
        Data gaps: {Object.entries(gaps).map(([k, n]) => `${k} (${n})`).join("; ")}.
        {" "}Rule skips: {Object.entries(skips).map(([k, n]) => `${k} (${n})`).join("; ")}.
      </p>
      <p>Settlement values: {Object.entries(settle).map(([k, n]) => `${k} ${n}`).join(", ")}.</p>
      {rec && (
        <p>
          Checked against the earlier Alpaca replay on the same settings: {signedUsd(rec.new_total_same_window)} here vs{" "}
          {signedUsd(rec.old_total)} there at a $0.05 spread, over the same window.
        </p>
      )}
    </section>
  );
}

function Assumptions({ report, f }) {
  return (
    <section className="fb-extras" aria-label="Backtest assumptions and sensitivity">
      <h3>Backtest assumptions &amp; sensitivity</h3>
      <Account report={report} f={f} />
      <YearBars perYearBySpread={report.per_year_by_spread} headlineWidth={report.headline?.width ?? 0.05} />
      <Sensitivity report={report} />
      <div className="fb-panels">
        <StopsByHour stopHours={report.stop_hours} />
        <WorstDays days={report.worst_days} />
      </div>
      <DataNotes report={report} f={f} />
    </section>
  );
}

export default function FullBacktestOverview({ report, strategyKey }) {
  const f = useMemo(() => verdictFacts(report), [report]);
  return (
    <BacktestOverview report={report} strategyKey={strategyKey}
      note={<AccountNote f={f} />} extras={<Assumptions report={report} f={f} />} />
  );
}
