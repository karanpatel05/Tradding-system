// Backtests on the Strategies page. Always in a striped band that says "Backtest, not your
// results", and never with a switch or Pause in it.
import { useMemo, useRef, useState } from "react";
import { api } from "../../api.js";
import { formatDay, formatMonth, formatWeekday, money, moneySigned, percent, tone, totalSigned } from "../comparison/comparisonData.js";
import { allDays, dailyResults, dayState } from "../comparison/daily.js";
import { appKeyOf, backtestFor, differsOf, splitByApp } from "../comparison/appStrategies.js";
import { staleText } from "../comparison/freshness.js";
import { FlyTrade, QqqTrade } from "../backtests/BacktestPnlTree.jsx";
import { ONLY_RESULT, OTHER_PRICES, WHY, backtestTree, fits, savedForm, savedReport } from "./backtestDays.js";
import "../comparison/comparison.css";
import "./onepage.css";

export const Badge = () => <b className="op-badge">Backtest, not your results</b>;

function Result({ x }) {
  return x.why ? <span className="op-why">{x.why}</span> : <b className={tone(x.pnl)}>{moneySigned(x.pnl)}</b>;
}

// Why there is nothing to show, for a band or the lower section.
export function Missing({ state, compact = false }) {
  const { data, error, retry } = state;
  if (data?.status === "published") return null;
  const text = error ? "The backtests couldn't be loaded." : !data ? "Loading backtests…"
    : data.status === "not_published" ? "No backtests have been published on this server yet." : "The published backtests can't be read.";
  return <p className="op-sub" role={error && !compact ? "alert" : undefined}>{text}{error && <> <button type="button" className="strat-inline-link" onClick={retry}>Try again</button></>}</p>;
}

// On a strategy's card.
export function BacktestBand({ state, keyName, onOpen }) {
  const data = state.data?.status === "published" ? state.data : null;
  const s = data && backtestFor(data.strategies, keyName);
  const day = data && allDays(data.strategies)[0];
  return (
    <div className="op-bt">
      <div className="op-bt-head"><Badge />{s && <span>{s.name} · 1 unit</span>}</div>
      {!data ? <Missing state={state} compact /> : !s ? <p className="op-sub">There is no backtest for this strategy.</p> : (
        <div className="op-bt-figs">
          <div><span>{formatWeekday(day)}</span><Result x={dayState(s, dailyResults(s), day)} /></div>
          <div><span>Total, {s.stats.days} days</span><b className={tone(s.stats.total)}>{totalSigned(s.stats.total)}</b></div>
          <button type="button" className="strat-inline-link" onClick={onOpen}>Results and positions</button>
        </div>
      )}
      {s && differsOf(keyName) && <p className="op-sub">{differsOf(keyName)}</p>}
      {data?.stale === true && <p className="op-sub re-warn">{staleText(data)}</p>}
    </div>
  );
}

// The options of one day, read once when the first day is opened.
function DayOptions({ backtest, day, saved }) {
  const form = savedForm(backtest)?.form;
  let body;
  if (day.why) body = <p className="op-sub">{WHY[day.why] ?? day.why}</p>;
  else if (!form) body = <p className="op-sub">{ONLY_RESULT}</p>;
  else if (saved.error) body = <p className="op-sub" role="alert">The options couldn&apos;t be loaded. Close this day and open it again.</p>;
  else if (!saved.trades) body = <p className="op-sub" role="status">Loading the options…</p>;
  else {
    const t = saved.trades[day.date];
    if (!fits(form, t, day.pnl)) body = <p className="op-sub">{OTHER_PRICES}</p>;
    else body = form === "fly" ? <FlyTrade t={t} underlying="XSP" /> : <QqqTrade t={t} costs={false} />;
  }
  return <div className="op-day-body" role="region" aria-label={`Options on ${formatDay(day.date)}`}>{body}</div>;
}

function Row({ level, open, onToggle, name, sub, children }) {
  return (
    <button type="button" className={"op-row op-l" + level} aria-expanded={open} onClick={onToggle}>
      <span className="op-chev" aria-hidden="true">›</span><span>{name}{sub && <small>{sub}</small>}</span>{children}
    </button>
  );
}
const Sum = ({ v }) => (v == null ? <span className="op-why">no trades</span> : <b className={tone(v)}>{totalSigned(v)}</b>);
const upDown = (x) => `${x.up} up, ${x.down} down`;

// Year, month, day, options.
export function BacktestTree({ strategy, all }) {
  const years = useMemo(() => backtestTree(strategy, all), [strategy, all]);
  const [open, setOpen] = useState(() => new Set([years[0]?.year, years[0]?.months[0]?.month]));
  const [saved, setSaved] = useState({ trades: null, error: false });
  const asked = useRef(false);
  const toggle = (id) => setOpen((o) => { const n = new Set(o); if (!n.delete(id)) n.add(id); return n; });
  const openDay = (d) => {
    toggle(d.date);
    const key = appKeyOf(strategy.strategy);
    if (d.why || !savedForm(strategy.strategy) || asked.current) return;
    asked.current = true;
    setSaved({ trades: null, error: false });
    api.backtestReports(key)
      .then((c) => { const r = savedReport(strategy.strategy, c?.reports); return r ? api.backtestReportTrades(key, r.id) : { trades: {} }; })
      .then((a) => setSaved({ trades: a.trades || {}, error: false }))
      .catch(() => { asked.current = false; setSaved({ trades: null, error: true }); });
  };
  return (
    <div className="op-tree">
      {years.map((y) => (
        <div key={y.year}>
          <Row level={1} open={open.has(y.year)} onToggle={() => toggle(y.year)} name={y.year} sub={upDown(y)}><Sum v={y.total} /></Row>
          {open.has(y.year) && y.months.map((m) => (
            <div key={m.month}>
              <Row level={2} open={open.has(m.month)} onToggle={() => toggle(m.month)} name={formatMonth(m.month)} sub={upDown(m)}><Sum v={m.total} /></Row>
              {open.has(m.month) && m.days.map((d) => (
                <div key={d.date}>
                  <Row level={3} open={open.has(d.date)} onToggle={() => openDay(d)} name={formatWeekday(d.date)}><Result x={d} /></Row>
                  {open.has(d.date) && <DayOptions backtest={strategy.strategy} day={d} saved={saved} />}
                </div>
              ))}
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}

// One backtest in full: on its strategy's own page, or alone.
export function BacktestFull({ strategy: s, data }) {
  return (
    <section className="op-bt op-bt-full" aria-labelledby="op-backtest">
      <div className="op-bt-head"><Badge /><span>{s.name} · 1 unit</span></div>
      <h2 id="op-backtest">Backtest result</h2>
      <p className="op-sub">What it would have made on past prices, for 1 unit. Prices and costs: {s.fills}.{s.checked_through && ` Tested through ${formatDay(s.checked_through)}.`}{s.flag && ` ${s.flag}.`}{differsOf(appKeyOf(s.strategy)) && ` ${differsOf(appKeyOf(s.strategy))}`}</p>
      {data.stale === true && <p className="op-sub re-warn">{staleText(data)}</p>}
      {s.status_note && <p className="op-sub re-warn">{s.status_note}</p>}
      <dl className="op-stats">
        <div><dt>Total</dt><dd className={tone(s.stats.total)}>{totalSigned(s.stats.total)}</dd><p>{s.stats.days} days</p></div>
        <div><dt>Days up</dt><dd>{percent(s.stats.win_pct)}</dd></div>
        <div><dt>Worst day</dt><dd className={tone(s.stats.worst_day)}>{money(s.stats.worst_day)}</dd></div>
      </dl>
      <p className="op-sub">Press a year, a month or a day to open it. A day shows its options.</p>
      <BacktestTree key={s.strategy} strategy={s} all={data.strategies} />
      <p className="op-sub op-bt-rules"><b>Rules tested:</b> {s.config}{s.note && <><br /><b>Keep in mind:</b> {s.note}</>}</p>
    </section>
  );
}

// Below the cards: the backtests no strategy of the app belongs to.
export function OtherBacktests({ state, appRows, onOpen, onCompare }) {
  const data = state.data?.status === "published" ? state.data : null;
  // Until the app's list is here, go by the fixed pairs, so none is called "without" by mistake.
  const others = useMemo(() => (appRows ? splitByApp(data?.strategies || [], appRows).others
    : (data?.strategies || []).filter((s) => !appKeyOf(s.strategy))), [data, appRows]);
  const day = data && allDays(data.strategies)[0];
  return (
    <section className="op-bt op-bt-full" aria-labelledby="op-others">
      <div className="op-bt-head"><Badge /></div>
      <h2 id="op-others">Backtests without a live strategy</h2>
      {!data ? <Missing state={state} /> : (
        <>
          <p className="op-sub">What they would have made on past prices, for 1 unit. None of these trades with your money.</p>
          <table className="table op-others">
            <thead><tr><th scope="col">Backtest</th><th scope="col">{formatWeekday(day)}</th><th scope="col">Total</th></tr></thead>
            <tbody>
              {others.map((s) => (
                <tr key={s.strategy}>
                  <th scope="row"><button type="button" className="strat-inline-link" onClick={() => onOpen(s.strategy)}>{s.name}</button></th>
                  <td><Result x={dayState(s, dailyResults(s), day)} /></td>
                  <td><b className={tone(s.stats.total)}>{totalSigned(s.stats.total)}</b></td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="op-more"><button type="button" className="btn" onClick={onCompare}>Compare all {data.strategies.length} backtests</button></p>
        </>
      )}
    </section>
  );
}
