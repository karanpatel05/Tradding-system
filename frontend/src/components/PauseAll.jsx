// Only on the error screens (the whole dashboard, or the Strategies page): stop new trades
// when no strategy's own card can be reached. It closes nothing. It uses nothing of the dashboard that may just have broken.
import { useState } from "react";
import { api } from "../api.js";
import { pauseAll } from "./pauseAll.js";
import { CLOSE_AT_ALPACA, OFF_TEXT } from "./strategySwitch.js";

export default function PauseAll() {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const run = async () => {
    setBusy(true);
    setResult(null);
    setResult(await pauseAll({ list: api.strategies, stop: api.stop }));
    setBusy(false);
    setConfirming(false);
  };
  return (
    <div className="pause-all">
      {!confirming ? (
        <button type="button" className="btn" onClick={() => setConfirming(true)}>Pause all strategies</button>
      ) : (
        <div className="pause-all-confirm" role="alertdialog" aria-label="Pause all strategies">
          <p>Pause every strategy that is on?</p>
          <p>{OFF_TEXT} Open trades stay open and are managed as usual.</p>
          <div className="crash-actions">
            <button type="button" className="btn ghost" disabled={busy} onClick={() => setConfirming(false)}>Cancel</button>
            <button type="button" className="btn primary" disabled={busy} onClick={run}>{busy ? "Pausing…" : "Pause all"}</button>
          </div>
        </div>
      )}
      <div role="status">
        {result?.error && <p className="pause-all-bad">{result.error}</p>}
        {result?.rows?.length === 0 && <p>There are no strategies to pause.</p>}
        {result?.rows?.length > 0 && (
          <ul>
            {result.rows.map((r) => <li key={r.key} className={r.ok ? undefined : "pause-all-bad"}><b>{r.name}:</b> {r.text}</li>)}
          </ul>
        )}
      </div>
      <p>{CLOSE_AT_ALPACA}</p>
    </div>
  );
}
