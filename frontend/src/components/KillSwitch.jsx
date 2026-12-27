import { useState } from "react";
import Contain from "./Contain.jsx";
import { api } from "../api.js";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { realMoneyWarning } from "./accountMode.js";
import { flattenText, killSummary, nothingSent } from "./killReport.js";

// Prominent emergency control. Cancels all strategy workers and flattens all
// positions. Shows the structured report so the user sees whether exposure
// actually reached zero (fully_flat) and whether the follow-up (K1) found anything
// left to resolve — not just "done".
export default function KillSwitch({ note = null }) {
  const mode = useAccountMode();
  const warning = realMoneyWarning(mode, "close every app position at market");
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const summary = killSummary(report);

  const fire = async () => {
    setBusy(true);
    setReport(null);
    try {
      setReport(await api.kill());
    } catch (err) {
      setReport({ error: err.message });
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  return (
    <div className="killswitch">
      {!confirming ? (
        <button
          className="btn danger big"
          onClick={() => setConfirming(true)}
          disabled={busy}
        >
          Emergency stop
        </button>
      ) : (
        <div className="kill-confirm">
          <span>Stop all strategies and flatten app-owned positions?</span>
          <Contain name="The note on Emergency stop">{note}</Contain>
          {warning && <span className="real-money">{warning}</span>}
          <button className="btn danger" onClick={fire} disabled={busy}>
            {busy ? "Killing…" : warning ? "Confirm (real money)" : "Confirm"}
          </button>
          <button
            className="btn ghost"
            onClick={() => setConfirming(false)}
            disabled={busy}
          >
            Cancel
          </button>
        </div>
      )}

      {summary && !report.error && (
        <div className={`banner ${summary.tone}`} role={summary.tone === "ok" ? "status" : "alert"}>
          {summary.headline}
          {summary.lines.length > 0 && (
            <ul className="kill-followup">
              {summary.lines.map((line, i) => (
                <li key={i}>
                  {line.text}
                  {line.alerted && <span className="kill-followup-tag"> · alerted</span>}
                </li>
              ))}
            </ul>
          )}{" "}
          Cancelled {report.tasks_cancelled?.length ?? 0} worker(s).
          {!nothingSent(report) && flattenText(report.flatten) && <> Flatten: {flattenText(report.flatten)}.</>}
          {Object.keys(report.tasks_failed || {}).length > 0 && (
            <> Failed: {Object.keys(report.tasks_failed).join(", ")}.</>
          )}
          {summary.note && <span className="kill-followup-note">{summary.note}</span>}
        </div>
      )}
      {report?.error && (
        <div className="banner error" role="alert">{summary.headline}</div>
      )}
    </div>
  );
}
