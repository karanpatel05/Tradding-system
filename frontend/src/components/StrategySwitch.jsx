// The On/Off switch, with an inline confirm (real money when turning ON in live or an
// unknown mode; OFF is the existing pause). The backend still enforces auth and readiness.
import { useEffect, useState } from "react";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { switchModel } from "./strategySwitch.js";
import "./strategies-redesign.css";

export default function StrategySwitch({ s, busy = false, note = null, pauseOnly = false, onTurnOn, onTurnOff }) {
  const mode = useAccountMode();
  // What was asked: "pause", "start" or null. The question never turns into the other one: when
  // the strategy was paused or started elsewhere meanwhile, it closes.
  const [asked, setAsked] = useState(null);
  const m = switchModel(s, mode);
  const now = m.on ? "pause" : "start";
  const confirming = asked === now && m.enabled;
  useEffect(() => { if (asked && !confirming) setAsked(null); }, [asked, confirming]);
  const ask = () => setAsked(now);
  // In the "Running now" row: only Pause, so nothing there can turn a strategy on.
  if (pauseOnly && !m.on) return null;
  return (
    <span className="sr-switch-wrap">
      {/* On: the word itself is a button too, so pausing is easy to find and to hit on a phone. */}
      {m.on && m.enabled ? (
        <button type="button" className="btn ghost sr-pause" disabled={busy || confirming} onClick={ask}
          aria-label={`Pause ${s?.name || "strategy"}`}>Pause</button>
      ) : <span className="sr-switch-label">{m.on ? "On" : "Off"}</span>}
      {!pauseOnly && <button
        type="button"
        role="switch"
        aria-checked={m.on}
        aria-label={`${s?.name || "Strategy"} ${m.on ? "on" : "off"}`}
        className="sr-switch"
        disabled={!m.enabled || busy || confirming}
        title={m.title}
        onClick={ask}
      />}
      {confirming && (
        <span className={"sr-confirm" + (m.confirm.realMoney ? " real" : "")} role="alertdialog" aria-label="Confirm">
          {m.confirm.lines.map((l) => <span key={l} className={m.confirm.realMoney ? "real-money" : "small"}>{l}</span>)}
          {note && <span className="small">{note}</span>}
          <span className="sr-confirm-actions">
            <button
              type="button"
              className={"btn " + (m.on ? "" : m.confirm.realMoney ? "danger" : "primary")}
              disabled={busy}
              onClick={async () => {
                // Close the confirm even if the call fails (the parent shows the error).
                try {
                  await (m.on ? onTurnOff?.() : onTurnOn?.());
                } finally {
                  setAsked(null);
                }
              }}
            >
              {!busy ? m.confirm.label : m.on ? "Pausing… up to 10 seconds" : "Working…"}
            </button>
            <button type="button" className="btn ghost" disabled={busy} onClick={() => setAsked(null)}>Cancel</button>
          </span>
        </span>
      )}
    </span>
  );
}
