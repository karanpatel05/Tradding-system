// The strategy's daily cap (ADR-0025): shown always, edited in live mode only, with a
// real-money confirm. The save carries the value the user saw (expected_cap); if the
// cap changed meanwhile the server answers 409 and the editor shows the new value and
// asks again. History lists the last changes.
import { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";
import { appliesText, capErrorText, capText, confirmText, parseCap, serverTime } from "./capEdit.js";

const whenEt = (iso) =>
  serverTime(iso)
    ? serverTime(iso).toLocaleString("en-US", {
        timeZone: "America/New_York", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
      }) + " ET"
    : "";

const SOURCE = { saved: "Set here", environment: "From the server's settings", default: "Default" };

export default function CapEditor({ keyName, name, onSaved }) {
  const [view, setView] = useState(null);
  const [hidden, setHidden] = useState(false);
  const [history, setHistory] = useState(null);
  const [input, setInput] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);

  const load = useCallback(() => {
    const cap = api.cap(keyName).then(setView, (e) => {
      // No cap for this strategy, or an older server without the route.
      if (e?.status === 404) setHidden(true);
      else setError(e.message);
    });
    const past = api.capHistory(keyName).then(setHistory, () => setHistory(null));
    return Promise.all([cap, past]);
  }, [keyName]);

  useEffect(() => {
    load();
  }, [load]);

  if (hidden) return null;
  const live = view?.mode === "live";
  const parsed = parseCap(input);
  const changed = parsed.value != null && view && parsed.value !== view.cap;

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await api.setCap(keyName, parsed.value, view.cap);
      setView(next);
      setInput("");
      setNotice(["Saved", appliesText(next.applies)].filter(Boolean).join(". "));
      api.capHistory(keyName).then(setHistory, () => {});
      onSaved?.();
    } catch (err) {
      setError(capErrorText(err));
      // Show what the cap is now, so the user confirms against the current value.
      if (err?.status === 409) load();
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  return (
    <div className="sd-cap" aria-label="Daily cap">
      <div className="sd-size-figure">
        <span>Daily cap</span>
        <b>{view ? capText(view.cap, view.unit) : "…"}</b>
        {view && (
          <p>
            {SOURCE[view.source] || "—"}
            {view.updated_at ? ` · ${whenEt(view.updated_at)}` : ""}
            {view.fund_units != null ? ` · today's allocation alone sizes ${capText(view.fund_units, view.unit)}` : ""}
          </p>
        )}
      </div>
      {view && live && (
        <form
          className="sd-size-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (!changed || busy) return;
            if (!confirming) {
              setNotice(null);
              setConfirming(true);
            } else save();
          }}
        >
          <label htmlFor={`sd-cap-${keyName}`}>New cap (whole number, 0 stops new entries)</label>
          <div className="sd-size-input">
            <input
              id={`sd-cap-${keyName}`}
              type="text"
              inputMode="numeric"
              placeholder={String(view.cap)}
              value={input}
              disabled={busy}
              onChange={(e) => {
                setInput(e.target.value);
                setConfirming(false);
                setError(null);
              }}
            />
            <button type="submit" className={"btn" + (confirming ? " danger" : changed ? " primary" : "")} disabled={busy || !changed}>
              {busy ? "Saving…" : confirming ? "Confirm (real money)" : "Save cap"}
            </button>
          </div>
          {input !== "" && parsed.error && <span className="small muted">{parsed.error}</span>}
          {confirming && (
            <div className="real-money" role="alert">
              {confirmText({ name, cap: view.cap, next: parsed.value, unit: view.unit, applies: view.applies }).map((l) => (
                <span key={l} className="sd-cap-line">{l}</span>
              ))}
              <button type="button" className="btn ghost tiny" onClick={() => setConfirming(false)}>Cancel</button>
            </div>
          )}
        </form>
      )}
      {view && !live && (
        <p className="strat-caption">The cap is edited here in live mode only; in paper it comes from the server's settings.</p>
      )}
      {notice && <p className="small muted" role="status">{notice}</p>}
      {error && <p className="banner error" role="alert">{error}</p>}
      {history?.length > 0 && (
        <details className="sd-cap-history">
          <summary>Cap history</summary>
          <ul>
            {history.map((h, i) => (
              <li key={`${h.at}-${i}`}>
                <span>{whenEt(h.at)}</span>
                <span>{capText(h.old, view?.unit)} → {capText(h.new, view?.unit)}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
