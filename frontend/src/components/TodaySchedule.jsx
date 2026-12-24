// Overview's Today's schedule: each strategy's state and entry/exit times, no money
// (today's figures are on Positions, history on Strategies).
import { useEffect, useState } from "react";
import { api } from "../api.js";
import { scheduleRows } from "./overviewData.js";

export default function TodaySchedule({ strategies, onOpenStrategy }) {
  const [details, setDetails] = useState({});
  const keys = strategies.map((s) => s.key).join(",");
  useEffect(() => {
    let alive = true;
    const load = () =>
      Promise.all(keys.split(",").filter(Boolean).map((k) => api.strategy(k).then((d) => [k, d], () => [k, null])))
        .then((pairs) => alive && setDetails(Object.fromEntries(pairs.filter(([, d]) => d))));
    load();
    const id = setInterval(load, 60000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [keys]);
  const rows = scheduleRows(strategies, details);
  return (
    <section className="card overview-schedule" aria-label="Today's schedule">
      <h2>Today's schedule</h2>
      {rows.length === 0 ? <p className="muted small">No strategies.</p> : (
        <table className="table">
          <thead><tr><th>Strategy</th><th>State</th><th>Entry</th><th>Exit</th><th /></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.key}>
                <td>{r.name}</td>
                <td><span className={`pill ${r.cls}`}>{r.state}</span></td>
                <td className="num">{r.entry}</td>
                <td className="num">{r.exit}</td>
                <td><button className="strat-inline-link" onClick={() => onOpenStrategy?.(r.key)}>Strategy →</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="small muted">Today's figures are on Positions; history is on Strategies.</p>
    </section>
  );
}
