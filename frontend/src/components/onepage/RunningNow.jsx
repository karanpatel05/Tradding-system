// "Running now", the first thing on the Strategies page: Pause for each strategy that is on.
import { useEffect, useState, useSyncExternalStore } from "react";
import { readNotices, readWaiting, subscribeNotices } from "../pauseNotice.js";
import PauseNotice from "../PauseNotice.jsx";
import StrategySwitch from "../StrategySwitch.jsx";
import { StatusMark } from "../strategyUi.jsx";
import { UNREAD, pauseRow } from "./pauseRow.js";
import "./onepage.css";

export default function RunningNow({ strategies, loaded, error, busy = {}, onPause }) {
  const notices = useSyncExternalStore(subscribeNotices, readNotices, readNotices);
  const waiting = useSyncExternalStore(subscribeNotices, readWaiting, readWaiting);
  // Pause must not wait for the list: after 3 seconds, or when it fails, it is offered without.
  const [late, setLate] = useState(false);
  useEffect(() => {
    if (loaded) return undefined;
    const id = setTimeout(() => setLate(true), 3000);
    return () => clearTimeout(id);
  }, [loaded]);
  const unread = !loaded && (Boolean(error) || late);
  const rows = pauseRow(unread ? UNREAD : strategies, notices, waiting);
  return (
    <section className="card op-run" aria-labelledby="op-run">
      <h2 id="op-run">Running now</h2>
      {rows.length > 0 && (
        <ul>
          {rows.map(({ row, s }) => (
            <li key={s.key}>
              <div className="op-run-line">
                <span className="op-run-name"><b>{s.name}</b><StatusMark s={s} /></span>
                <StrategySwitch s={s} pauseOnly busy={busy[s.key] === "pause" || Boolean(waiting[s.key])} onTurnOff={() => onPause(row)} />
              </div>
              <PauseNotice keyName={s.key} s={row} />
            </li>
          ))}
        </ul>
      )}
      {unread ? <p className="op-run-none re-warn">The app can&apos;t tell right now which strategies are on. You can still press Pause. One that is off stays off.</p>
        : !loaded ? <p className="op-run-none">Reading your strategies…</p>
        : !rows.length && <p className="op-run-none">No strategy is on.</p>}
      {loaded && error && <p className="op-run-none re-warn">This list couldn&apos;t be refreshed, so it may be out of date.</p>}
    </section>
  );
}
