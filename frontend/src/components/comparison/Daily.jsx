// Backtest results by day, never the account's: the latest day for every strategy without opening anything, then every day.
import { useMemo, useState } from "react";
import { ALL, formatWeekday, moneySigned, shade, tone } from "./comparisonData.js";
import { splitByApp } from "./appStrategies.js";
import { NO_BACKTEST, allDays, dailyResults, dayCounts, dayState } from "./daily.js";

const STEP = 30;

const Label = ({ s }) => <>{s.label}{s.backtest && <small>Backtest: {s.backtest}</small>}{s.differs && <small>{s.differs}</small>}</>;

function DayList({ title, rows, daily, day }) {
  if (!rows.length) return null;
  return (
    <>
      <h3 className="cmp-h3">{title}</h3>
      <ul className="cmp-day-list" aria-label={`${title}, ${formatWeekday(day)}`}>
        {rows.map((s) => {
          const x = dayState(s, daily.get(s.strategy), day);
          return (
            <li key={s.strategy}><span><Label s={s} /></span>
              {x.why ? <span className="cmp-why">{x.why}</span> : <b className={tone(x.pnl)}>{moneySigned(x.pnl)}</b>}</li>
          );
        })}
      </ul>
    </>
  );
}

// `all`: every backtest, also the ones filtered out. A day on which none of the shown ones
// traded is still a trading day, and stays in the list. `appRows`: the Strategies page's list.
export default function Daily({ strategies, all = strategies, appRows = null, underlying = ALL }) {
  const [picked, setPicked] = useState(null);
  const [shown, setShown] = useState(STEP);
  const { app, others } = useMemo(() => splitByApp(strategies, appRows, underlying), [strategies, appRows, underlying]);
  const daily = useMemo(() => new Map(strategies.map((s) => [s.strategy, dailyResults(s)])), [strategies]);
  const peers = useMemo(() => new Map([...daily].map(([k, m]) => [k, [...m.values()]])), [daily]);
  const days = useMemo(() => allDays(all), [all]);
  if (!days.length) return null;
  const at = Math.max(0, days.indexOf(picked));
  const day = days[at];
  const rows = [...app, ...others].filter((s) => !s.none);
  const c = dayCounts(rows.map((s) => dayState(s, daily.get(s.strategy), day)));
  const left = days.length - shown;
  return (
    <section className="card" aria-labelledby="cmp-days">
      <h2 id="cmp-days">Backtest results by day</h2>
      <p className="cmp-sub">What each strategy would have made that day, in dollars per 1 unit, like the totals on this page. <b>Not your account&apos;s results; those are in the Journal.</b> A day without a result says why.</p>
      <div className="cmp-day-bar">
        <button type="button" className="btn" aria-label="One day back" disabled={at >= days.length - 1} onClick={() => setPicked(days[at + 1])}>‹</button>
        <div className="cmp-day-name" aria-live="polite">
          <b>{formatWeekday(day)}</b>
          <span>{[`${c.up} up`, `${c.down} down`, c.flat && `${c.flat} at $0`, c.none && `${c.none} without a result`].filter(Boolean).join(", ")}</span>
          {at === 0 ? <span>Latest day</span> : <button type="button" className="strat-inline-link" onClick={() => setPicked(null)}>Go to the latest day</button>}
        </div>
        <button type="button" className="btn" aria-label="One day forward" disabled={at === 0} onClick={() => setPicked(days[at - 1])}>›</button>
      </div>
      <DayList title="Backtests of your strategies" rows={app} daily={daily} day={day} />
      <DayList title={app.length ? "Other backtests" : "Backtests"} rows={others} daily={daily} day={day} />
      <h3 className="cmp-h3">Every day, newest first</h3>
      <div className="cmp-month-box" role="region" aria-label="Backtest results of every day" tabIndex={0}>
        <table className="table cmp-table cmp-months cmp-days">
          <thead><tr><th scope="col" className="txt cmp-first">Day</th>{rows.map((s) => <th key={s.strategy} scope="col" title={s.backtest ? `Backtest: ${s.backtest}` : undefined}>{s.label}</th>)}</tr></thead>
          <tbody>
            {days.slice(0, shown).map((d) => (
              <tr key={d}>
                <th scope="row" className="txt cmp-first">{formatWeekday(d)}</th>
                {rows.map((s) => {
                  const x = dayState(s, daily.get(s.strategy), d);
                  if (x.why) return <td key={s.strategy} className="cmp-why">{x.why}</td>;
                  const strength = shade(x.pnl, peers.get(s.strategy));
                  if (!strength) return <td key={s.strategy}>{moneySigned(x.pnl)}</td>;
                  return <td key={s.strategy} className={"cmp-shade " + tone(x.pnl)} style={{ "--shade": strength + "%" }}>{moneySigned(x.pnl)}</td>;
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {left > 0 && (
        <p className="cmp-more">
          <button type="button" className="btn" onClick={() => setShown((n) => n + STEP)}>Show {Math.min(STEP, left)} more days</button>
          <span className="muted small">{shown} of {days.length} days</span>
        </p>
      )}
      {app.some((s) => s.none) && <p className="cmp-sub">“{NO_BACKTEST}”: a strategy on the Strategies page that isn&apos;t backtested here.</p>}
    </section>
  );
}
