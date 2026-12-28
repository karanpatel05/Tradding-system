// The strategy's daily cap (ADR-0025): shown always, edited in live mode only, with a
// real-money confirm. Opening the confirm re-reads the cap, so its text (old value and
// when it applies) is current; the save carries that old value (expected_cap). If the
// cap changed meanwhile the server answers 409: the editor shows the new value and the
// user starts again. Confirm is its own button inside the warning, so Enter in the
// field or a double-click on Save can't confirm unread. History lists the last changes.
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { pairView } from "./rangeEdge.js";
import { appliesText, capErrorText, capText, confirmText, parseCap, serverTime } from "./capEdit.js";

const whenEt = (iso) =>
  serverTime(iso)
    ? serverTime(iso).toLocaleString("en-US", {
        timeZone: "America/New_York", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
      }) + " ET"
    : "";

const SOURCE = { saved: "Set here", environment: "From the server's settings", default: "Default" };

// `both`: the limit for both QQQ spreads (qqq_both). With none saved its cap is null and it
// follows the main spread's; `pair` then has the limit in force. `onView` gets each answer.
export default function CapEditor({ keyName, name, onSaved, focus = false, both = false, onView }) {
  const [view, setView] = useState(null);
  const [hidden, setHidden] = useState(false);
  const [history, setHistory] = useState(null);
  const [input, setInput] = useState("");
  // The change being confirmed: {from, to, applies, unit}, from a fresh GET.
  const [pending, setPending] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  // Opened from a list card's "Edit": bring the cap into view once, and focus its field.
  const box = useRef(null);
  const focused = useRef(false);

  const loadHistory = useCallback(
    () => api.capHistory(keyName).then(setHistory, () => setHistory(null)),
    [keyName],
  );
  // Read the cap; returns it (or null). A failed read keeps any message already shown.
  const loadView = useCallback(
    () =>
      api.cap(keyName).then(
        (v) => {
          setView(v);
          onView?.(v);
          return v;
        },
        (e) => {
          // No cap for this strategy, or an older server without the route.
          if (e?.status === 404) setHidden(true);
          else setError((prev) => prev || e.message);
          return null;
        },
      ),
    [keyName, onView],
  );

  useEffect(() => {
    loadView();
    loadHistory();
  }, [loadView, loadHistory]);

  // A confirm only stands for the value it was opened against.
  useEffect(() => {
    if (pending && view && view.cap !== pending.from) setPending(null);
  }, [view, pending]);

  useEffect(() => {
    if (!focus || !view || focused.current || !box.current) return undefined;
    focused.current = true;
    // The page above keeps growing as its other cards load, so bring the cap back into
    // view a few times while the layout settles (only while it is off-screen).
    const bring = () => {
      const el = box.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      if (r.top < 0 || r.bottom > window.innerHeight) el.scrollIntoView({ block: "center" });
    };
    bring();
    box.current.querySelector("input")?.focus({ preventScroll: true });
    const timers = [400, 1200, 2500].map((ms) => setTimeout(bring, ms));
    return () => timers.forEach(clearTimeout);
  }, [focus, view]);

  if (hidden) return null;
  const mode = view?.mode;
  const title = both ? "Both QQQ spreads" : "Daily cap";
  const pair = both ? pairView(view?.pair) : null;
  // A value in the history or the confirm: null means it followed the main spread.
  const valueText = (v, unit) => (both && v == null ? "the main spread's limit" : capText(v, unit));
  const parsed = parseCap(input);
  const changed = parsed.value != null && view && parsed.value !== view.cap;

  const openConfirm = async () => {
    if (!changed || busy || pending) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const fresh = await loadView();
      if (!fresh) return;
      if (fresh.mode !== "live") return;
      if (parsed.value === fresh.cap) {
        setNotice(`The ${both ? "limit" : "cap"} is already ${capText(fresh.cap, fresh.unit)}.`);
        return;
      }
      setPending({ from: fresh.cap, to: parsed.value, applies: fresh.applies, unit: fresh.unit });
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    if (!pending || busy) return;
    setBusy(true);
    setError(null);
    try {
      const next = await api.setCap(keyName, pending.to, pending.from);
      setPending(null);
      setView(next);
      onView?.(next);
      setInput("");
      setNotice(["Saved", both && pending.from == null ? "It no longer follows the main spread's limit" : null, appliesText(next.applies)].filter(Boolean).join(". "));
      loadHistory();
      onSaved?.();
    } catch (err) {
      setPending(null);
      setError(capErrorText(err, both ? "limit" : "cap"));
      // Show what the cap is now before the user can start again.
      if (err?.status === 409) await Promise.all([loadView(), loadHistory()]);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="sd-cap" aria-label={title} ref={box}>
      <div className="sd-size-figure">
        <span>{title}</span>
        <b>{!view ? "…" : both ? pair?.limit.replace(/^At most /, "") || "Unknown" : capText(view.cap, view.unit)}</b>
        {pair && <p>{[pair.follows, pair.loss].filter(Boolean).join(". ")}.</p>}
        {both && view?.cap != null && <p>No longer follows the main spread&apos;s limit. It can be changed, not removed.</p>}
        {view && (!both || view.updated_at) && (
          <p>
            {SOURCE[view.source] || "—"}
            {view.updated_at ? ` · ${whenEt(view.updated_at)}` : ""}
            {view.fund_units == null ? "" : view.fund_units === 0 ? " · today's allocation has no money for it"
              : ` · today's allocation alone sizes ${capText(view.fund_units, view.unit)}`}
          </p>
        )}
      </div>
      {view && mode === "live" && (!both || view.pair?.known === true) && (
        <form
          className="sd-size-form"
          onSubmit={(e) => {
            e.preventDefault();
            openConfirm();
          }}
        >
          <label htmlFor={`sd-cap-${keyName}`}>{both ? "New limit for both" : "New cap"} (whole number, 0 stops new entries)</label>
          <div className="sd-size-input">
            <input
              id={`sd-cap-${keyName}`}
              type="text"
              inputMode="numeric"
              placeholder={String(view.cap ?? view.pair?.limit ?? "")}
              value={input}
              disabled={busy}
              onChange={(e) => {
                setInput(e.target.value);
                setPending(null);
                setError(null);
              }}
            />
            <button type="submit" className={"btn" + (changed && !pending ? " primary" : "")} disabled={busy || !changed || Boolean(pending)}>
              {busy && !pending ? "Checking…" : both ? "Save limit" : "Save cap"}
            </button>
          </div>
          {input !== "" && parsed.error && <span className="small muted">{parsed.error}</span>}
          {pending && (
            <div className="real-money" role="alert">
              {confirmText({ name, cap: pending.from, next: pending.to, unit: pending.unit, applies: pending.applies, both }).map((l) => (
                <span key={l} className="sd-cap-line">{l}</span>
              ))}
              <span className="sd-cap-actions">
                <button type="button" className="btn danger" onClick={save} disabled={busy}>
                  {busy ? "Saving…" : "Confirm (real money)"}
                </button>
                <button type="button" className="btn ghost" onClick={() => setPending(null)} disabled={busy}>Cancel</button>
              </span>
            </div>
          )}
        </form>
      )}
      {view && mode === "paper" && (
        <p className="strat-caption">{both ? "This limit is edited here in live mode only." : "The cap is edited here in live mode only; in paper it comes from the server's settings."}</p>
      )}
      {view && mode !== "live" && mode !== "paper" && (
        <p className="strat-caption">{both ? "This limit" : "The cap"} can't be edited while the account mode is unclear.</p>
      )}
      {notice && <p className="small muted" role="status">{notice}</p>}
      {error && <p className="banner error" role="alert">{error}</p>}
      {history?.length > 0 && (
        <details className="sd-cap-history">
          <summary>{both ? "Limit history" : "Cap history"}</summary>
          <ul>
            {history.map((h, i) => (
              <li key={`${h.at}-${i}`}>
                <span>{whenEt(h.at)}</span>
                <span>{valueText(h.old, view?.unit)} → {valueText(h.new, view?.unit)}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
