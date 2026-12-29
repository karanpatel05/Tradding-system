// P&L by day: the latest day for every strategy without opening anything, then every day.
import { useMemo, useState } from "react";
import { formatWeekday, moneySigned, shade, tone } from "./comparisonData.js";
import { allDays, dailyResults, dayCounts, dayState } from "./daily.js";

const STEP = 30;

// `all`: every strategy, also the ones filtered out. A day on which none of the shown ones
// traded is still a trading day, and stays in the list.
export default function Daily({ strategies, all = strategies }) {
  const [picked, setPicked] = useState(null);
  const [shown, setShown] = useState(STEP);
  const daily = useMemo(() => new Map(strategies.map((s) => [s.strategy, dailyResults(s)])), [strategies]);
  const days = useMemo(() => allDays(all), [all]);
  const tops = useMemo(() => new Map([...daily].map(([k, m]) => [k, [...m.values()]])), [daily]);
  if (!days.length) return null;
  const at = Math.max(0, days.indexOf(picked));
  const day = days[at];
  const states = strategies.map((s) => dayState(s, daily.get(s.strategy), day));
  const c = dayCounts(states);
  return (
    <section className="card" aria-labelledby="cmp-days">
      <h2 id="cmp-days">P&amp;L by day</h2>
      <p className="cmp-sub">Dollars per 1 unit of each strategy, the same as the totals on this page. A day without a result says why.</p>
      <div className="cmp-day-bar">
        <button type="button" className="btn" aria-label="One day back" disabled={at >= days.length - 1} onClick={() => setPicked(days[at + 1])}>‹</button>
        <div className="cmp-day-name" aria-live="polite">
          <b>{formatWeekday(day)}</b>
          <span>{at === 0 ? "Latest day · " : ""}{[`${c.up} up`, `${c.down} down`, c.flat && `${c.flat} at $0`, c.none && `${c.none} without a result`].filter(Boolean).join(", ")}</span>
        </div>
        <button type="button" className="btn" aria-label="One day forward" disabled={at === 0} onClick={() => setPicked(days[at - 1])}>›</button>
        {at > 0 && <button type="button" className="strat-inline-link" onClick={() => setPicked(null)}>Latest day</button>}
      </div>
      <ul className="cmp-day-list" aria-label={`Results on ${formatWeekday(day)}`}>
        {strategies.map((s, i) => (
          <li key={s.strategy}><span>{s.name}</span>
            {states[i].why ? <span className="cmp-why">{states[i].why}</span> : <b className={tone(states[i].pnl)}>{moneySigned(states[i].pnl)}</b>}</li>
        ))}
      </ul>
      <h3 className="cmp-h3">Every day, newest first</h3>
      <div className="cmp-month-box" role="region" aria-label="P&L of every day" tabIndex={0}>
        <table className="table cmp-table cmp-months cmp-days">
          <thead><tr><th scope="col" className="txt cmp-first">Day</th>{strategies.map((s) => <th key={s.strategy} scope="col">{s.name}</th>)}</tr></thead>
          <tbody>
            {days.slice(0, shown).map((d) => (
              <tr key={d}>
                <th scope="row" className="txt cmp-first">{formatWeekday(d)}</th>
                {strategies.map((s) => {
                  const x = dayState(s, daily.get(s.strategy), d);
                  if (x.why) return <td key={s.strategy} className="cmp-why">{x.why}</td>;
                  const strength = shade(x.pnl, tops.get(s.strategy));
                  return <td key={s.strategy} className={strength ? "cmp-shade " + tone(x.pnl) : undefined} style={strength ? { "--shade": strength + "%" } : undefined}>{moneySigned(x.pnl)}</td>;
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {shown < days.length && <p className="cmp-more"><button type="button" className="btn" onClick={() => setShown((n) => n + STEP)}>Show {Math.min(STEP, days.length - shown)} more days</button> <span className="muted small">{Math.min(shown, days.length)} of {days.length} days</span></p>}
    </section>
  );
}
