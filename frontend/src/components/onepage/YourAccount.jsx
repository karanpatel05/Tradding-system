// "Your account": what the live strategies really made, per day, from the Journal's own answer.
import { useEffect, useMemo, useState } from "react";
import { api } from "../../api.js";
import { useAccountMode } from "../../hooks/useAccountMode.js";
import { isPaper } from "../accountMode.js";
import { shortName, signedUsd } from "../journalData.js";
import "./onepage.css";
import { NO_TRADE, calendarReader, cellOf, figuresOf, holdingNow, morningOf, noteOf, nyToday, otherOf, withHolding } from "./accountDays.js";

const FIRST = 6, STEP = 30, RETRY_MS = 60_000;
const text = (options) => new Intl.DateTimeFormat("en-US", { timeZone: "UTC", ...options });
const dayText = text({ weekday: "short", month: "short", day: "numeric" });
const yearText = text({ weekday: "short", month: "short", day: "numeric", year: "numeric" });
const sinceText = text({ month: "short", day: "numeric", year: "numeric" });
const monthText = text({ month: "long" });
const at = (iso) => new Date(iso + "T12:00:00Z");
const tone = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");

// The calendar, read when the page opens, on Refresh, and when the strategies' own figures
// have changed (`stamp`; null: the list isn't read yet). A failed read keeps the last
// answer, says so, and is tried again every minute.
const readDays = calendarReader((from, to) => api.calendar(from, to));
function useCalendar(stamp, reload) {
  const [state, setState] = useState({ days: null, error: null });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (stamp === null) return undefined;
    let alive = true;
    readDays(nyToday(), reload).then(
      (days) => alive && setState({ days, error: null }),
      (e) => alive && setState((s) => ({ ...s, error: e.message || "Request failed" })),
    );
    return () => { alive = false; };
  }, [stamp, reload, attempt]);
  useEffect(() => {
    if (!state.error) return undefined;
    const id = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS);
    return () => clearTimeout(id);
  }, [state]);
  return { ...state, retry: () => setAttempt((n) => n + 1) };
}

function Figure({ label, p, none }) {
  const note = noteOf(p, none);
  return (
    <div><dt>{label}</dt><dd className={tone(p.pnl)}>{p.pnl === null ? "—" : signedUsd(p.pnl)}</dd>{note && <p className={p.provisional ? "op-prov" : undefined}>{note}</p>}</div>
  );
}

function Cell({ x }) {
  if (!x) return <span className="op-why">{NO_TRADE}</span>;
  if (x.why) return <span className="op-why">{x.why}</span>;
  const note = [x.provisional && "provisional", x.unpriced > 0 && `without ${x.unpriced} unknown`, x.open && (x.open === true ? "without what is still open" : "a part may still be open")].filter(Boolean).join(", ");
  return <><b className={tone(x.pnl)}>{signedUsd(x.pnl)}</b>{note && <small className={x.provisional ? "op-prov" : undefined}>{note}</small>}</>;
}

// Exported for the render tests. `strategies`: the ready ones, null while unread.
export function AccountView({ days: read, strategies, today = nyToday(), paper = false }) {
  const [shown, setShown] = useState(FIRST);
  const holding = useMemo(() => holdingNow(strategies), [strategies]);
  const days = useMemo(() => withHolding(read, today, holding), [read, today, holding]);
  const f = useMemo(() => figuresOf(days, today, holding), [days, today, holding]);
  const columns = (strategies || []).filter((s) => !s.external_runner);
  const keys = columns.map((s) => s.key);
  const rows = days.slice(0, shown);
  const ctx = { today, holding };
  // On a phone a strategy with nothing to show in these days gives its place to the others.
  const empty = (key) => rows.every((d) => cellOf(d, key, ctx).why === NO_TRADE);
  const other = rows.some((d) => otherOf(d, keys));
  const thisYear = today.slice(0, 4);
  const left = days.length - shown;
  return (
    <>
      <p className="op-sub">{paper ? "Results on Alpaca's paper account, not real money" : "Real results of your strategies"}, after fees, with the same figures as in the Journal. Deposits don&apos;t count.</p>
      <dl className="op-stats">
        <Figure label="Today, closed trades" p={f.today} none="no trade yet" />
        <Figure label={monthText.format(at(today))} p={f.month} />
        <Figure label={f.since ? `Since ${sinceText.format(at(f.since))}` : "All days"} p={f.all} />
      </dl>
      {days.length === 0 ? <p className="op-sub">{f.today.unsure ? "" : "No trades yet. "}Each day with a trade appears here.</p> : (
        <>
          <div className="table-scroll" role="region" aria-label="Your results by day" tabIndex={0}>
            <table className="table op-days">
              <thead><tr><th scope="col">Day</th>
                {columns.map((s) => <th key={s.key} scope="col" title={s.name} className={empty(s.key) ? "op-xs" : undefined}>{shortName(s.key, s.name)}</th>)}
                {other && <th scope="col">Other</th>}<th scope="col">Total</th></tr></thead>
              <tbody>
                {rows.map((d) => (
                  <tr key={d.date}>
                    <th scope="row">{(d.date.slice(0, 4) === thisYear ? dayText : yearText).format(at(d.date))}{d.date === today && <small>today</small>}</th>
                    {columns.map((s) => <td key={s.key} className={empty(s.key) ? "op-xs" : undefined}><Cell x={cellOf(d, s.key, ctx)} /></td>)}
                    {other && <td><Cell x={otherOf(d, keys)} /></td>}
                    <td>{d.pnl === null ? <span className="op-why">{noteOf({ ...d, provisional: false })}</span>
                      : <><b className={tone(d.pnl)}>{signedUsd(d.pnl)}</b>{noteOf(d) && <small className={d.provisional ? "op-prov" : undefined}>{noteOf(d)}</small>}</>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="op-more">
            {left > 0 && <button type="button" className="btn" onClick={() => setShown((n) => n + STEP)}>Show {Math.min(STEP, left)} more days</button>}
            <span>Days without a trade aren&apos;t listed.{f.all.provisional > 0 && " Provisional: a trade held to expiry that Alpaca hasn't booked yet. Its result can still change the next morning."}</span>
          </p>
        </>
      )}
    </>
  );
}

export default function YourAccount({ strategies, listFailed = false, reload = 0 }) {
  const paper = isPaper(useAccountMode());
  // The list is read again every minute; only a changed figure reads the calendar again.
  // Once more on every day, and at 10 in the morning: by then yesterday's results are booked, also
  // those of a month or year that is over, which no figure in the list shows.
  const stamp = JSON.stringify([morningOf(), (strategies || []).map((s) => [s.key, s.month_pnl, s.year_pnl, s.month_unpriced_count, s.holdings?.open_legs, s.holdings?.pending_settlement, s.session?.realized_pnl, s.session?.pnl_status])]);
  const { days, error, retry } = useCalendar(strategies || listFailed ? stamp : null, reload);
  return (
    <section className="card op-account" aria-labelledby="op-account">
      <h2 id="op-account">Your account</h2>
      {error && (
        <p className="op-sub re-warn" role="alert">{days ? "These figures couldn't be refreshed, so they may be out of date." : "Your results couldn't be loaded."}{" "}
          <button type="button" className="strat-inline-link" onClick={retry}>Try again</button></p>
      )}
      {days ? <AccountView days={days} strategies={strategies} paper={paper} /> : !error && <p className="op-sub" role="status">Loading your results…</p>}
    </section>
  );
}
